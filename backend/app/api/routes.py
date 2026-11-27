"""All HTTP endpoints under /api. Read-only analytics; nothing here places orders."""

from __future__ import annotations

import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import repository as repo
from app.calc.simulator import PRESET_AMOUNTS_RUPEES, ASSUMPTIONS, default_scenarios, instrument_scenario, simulate
from app.auth import CurrentUser, current_user, get_admin_session, get_session, require_admin
from app.importer.run import format_report, import_workbook
from app.market.service import refresh_prices
from app.money import rupees_to_paise
from app.resolve.service import decide, resolve_identifiers
from app.services import portfolio as pf
from app.timeutil import as_utc

router = APIRouter(prefix="/api")
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


@router.get("/health")
def health():
    """Public liveness + database check for uptime monitors. Reveals nothing else."""
    from fastapi.responses import JSONResponse
    from sqlalchemy import text as sa_text

    from app.db import get_engine

    engine = get_engine()
    dialect = getattr(getattr(engine, "dialect", None), "name", "unknown")  # "postgresql" in production; never host
    try:
        with engine.connect() as conn:
            conn.execute(sa_text("SELECT 1"))
    except Exception:
        return JSONResponse({"status": "unavailable", "database": dialect}, status_code=503)
    return {"status": "ok", "database": dialect}


# ---------------- import
def _import_log(op: str, t0: float, status: int, stage: str, outcome: str, nbytes: int | None,
                report: dict | None = None, error: str | None = None) -> None:
    """One `import_stage` line per import request (the request id is added by the logger): enough to find where it
    failed (upload, parse, write, resolve) from the id shown in the browser. Counts only, never workbook content."""
    import logging
    import time

    from app.logging_config import event

    tr = (report or {}).get("transactions", {})
    fields = {"op": op, "stage": stage, "outcome": outcome, "status": status, "file_bytes": nbytes,
              "rows": tr.get("rows_in_sheet"), "errors": len(tr.get("errors", [])) if report else None,
              "fatal": len(report["fatal"]) if report else None,
              "duration_ms": round((time.perf_counter() - t0) * 1000)}
    if error:
        fields["error"] = error
    level = logging.WARNING if outcome in ("rejected", "fatal", "error") else logging.INFO
    event(logging.getLogger("app.importer"), "import_stage", level, **{k: v for k, v in fields.items() if v is not None})


def _log_report(op: str, t0: float, nbytes: int, report: dict) -> None:
    if report["fatal"]:
        _import_log(op, t0, 200, report.get("failed_stage") or "parse", "fatal", nbytes, report)
    else:
        _import_log(op, t0, 200, "done", "row_errors" if report["transactions"]["errors"] else "ok", nbytes, report)


def _checked_upload(op: str, t0: float, filename: str | None, data: bytes) -> str:
    """Extension + zip signature + size (the content type is ignored); a 400/413 with the reason otherwise."""
    from app.importer.upload import UploadRejected, check_upload

    try:
        return check_upload(filename, data, MAX_UPLOAD_BYTES)
    except UploadRejected as e:
        _import_log(op, t0, e.status, "upload", "rejected", len(data))
        raise HTTPException(e.status, e.message) from None


def _commit(op: str, t0: float, session: Session, nbytes: int, report: dict) -> None:
    try:
        session.commit()
    except Exception as e:
        _import_log(op, t0, 500, "write", "error", nbytes, report, error=type(e).__name__)
        raise


@router.post("/import")
async def upload(background: BackgroundTasks, file: UploadFile = File(...), resolve: bool = True,
                 session: Session = Depends(get_session)):
    import time

    t0 = time.perf_counter()
    data = await file.read()
    name = _checked_upload("upload", t0, file.filename, data)
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "upload.xlsx"
        p.write_bytes(data)
        report = import_workbook(session, p, file_name=name)
    _commit("upload", t0, session, len(data), report)
    _log_report("upload", t0, len(data), report)
    resolution = _defer_resolution(background, session) if report["ok"] and resolve else None
    return {"report": report, "text": format_report(report), "resolution": resolution}


BACKGROUND_RESOLUTION = {
    "summary": "running in the background (NSE securities lists and AMFI NAVAll.txt); new matches appear on "
               "Mappings in a minute or two",
    "background": True,
}


def _resolve_after_import(user_id: int, request_id: str) -> None:
    """Identifier matching + classification after an import. They download the NSE lists and AMFI NAVAll.txt
    (each up to http_timeout_seconds, and the cache is empty after every Render restart), so they never run inside
    the request: on Render Free a hanging source turned Confirm into a 2-minute request. Never raises."""
    import logging
    import time

    from app.db import session_scope
    from app.logging_config import REQUEST_ID, event

    log = logging.getLogger("app.importer")
    token = REQUEST_ID.set(request_id)  # the background lines carry the Confirm request's id
    t0 = time.perf_counter()
    try:
        with session_scope(user_id=user_id) as s:
            res = resolve_identifiers(s)
        from app.services.classification import refresh_classification

        with session_scope(user_id=user_id) as s:
            refresh_classification(s)
        event(log, "import_stage", op="resolve", stage="resolve", outcome="ok",
              candidates=res.get("created"), problems=len(res.get("errors", [])),
              duration_ms=round((time.perf_counter() - t0) * 1000))
    except Exception as e:
        event(log, "import_stage", logging.WARNING, op="resolve", stage="resolve", outcome="failed",
              error=type(e).__name__, duration_ms=round((time.perf_counter() - t0) * 1000))
    finally:
        REQUEST_ID.reset(token)


def _defer_resolution(background: BackgroundTasks, session: Session) -> dict:
    from app.logging_config import REQUEST_ID

    background.add_task(_resolve_after_import, session.info["user_id"], REQUEST_ID.get())
    return dict(BACKGROUND_RESOLUTION)


PREVIEW_TTL_HOURS = 24


@router.post("/import/preview")
async def import_preview(file: UploadFile = File(...), session: Session = Depends(get_session)):
    """Dry run. The file is kept (per user, in the DB) under its sha256 so Confirm applies exactly what was previewed."""
    import hashlib
    from datetime import timedelta

    from sqlalchemy import delete as sa_delete, select as sa_select

    from app.importer.run import preview_workbook
    from app.models import ImportPreview
    from app.timeutil import utcnow

    import time

    t0 = time.perf_counter()
    data = await file.read()
    name = _checked_upload("preview", t0, file.filename, data)
    token = hashlib.sha256(data).hexdigest()
    session.execute(sa_delete(ImportPreview).where(ImportPreview.created_at < utcnow() - timedelta(hours=PREVIEW_TTL_HOURS)))
    if session.scalar(sa_select(ImportPreview).where(ImportPreview.token == token)) is None:
        session.add(ImportPreview(token=token, file_name=name, content=data))
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "preview.xlsx"
        path.write_bytes(data)
        report = preview_workbook(session, path, file_name=name)
    # Commit now: FastAPI closes the session dependency only after the response is sent, and a Confirm sent right
    # after this answer must find the stored preview (it got a 404 on a slow 0.1 CPU instance).
    _commit("preview", t0, session, len(data), report)
    _log_report("preview", t0, len(data), report)
    return {"token": token, "file_name": name, "report": report, "text": format_report(report)}


class ConfirmIn(BaseModel):
    token: str


@router.post("/import/confirm")
def import_confirm(body: ConfirmIn, background: BackgroundTasks, session: Session = Depends(get_session)):
    import hashlib
    import re as _re
    import time

    t0 = time.perf_counter()

    from sqlalchemy import select as sa_select

    from app.models import ImportPreview

    if not _re.fullmatch(r"[0-9a-f]{64}", body.token):
        raise HTTPException(422, "invalid token")
    pv = session.scalar(sa_select(ImportPreview).where(ImportPreview.token == body.token))
    if pv is None:
        _import_log("confirm", t0, 404, "upload", "rejected", None)
        raise HTTPException(404, "Preview expired or not found (it is used once, and kept for 24 hours). If you "
                                 "confirmed it already, check Import history; otherwise upload the file again.")
    if hashlib.sha256(pv.content).hexdigest() != body.token:
        raise HTTPException(409, "The previewed file changed; upload it again")
    nbytes = len(pv.content)
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "confirm.xlsx"
        path.write_bytes(pv.content)
        report = import_workbook(session, path, file_name=pv.file_name)
    session.delete(pv)
    _commit("confirm", t0, session, nbytes, report)
    _log_report("confirm", t0, nbytes, report)
    resolution = _defer_resolution(background, session) if report["ok"] else None
    return {"report": report, "text": format_report(report), "resolution": resolution}


@router.get("/import/runs")
def import_runs(session: Session = Depends(get_session)):
    return [{"id": r.id, "started_at": as_utc(r.started_at).isoformat(), "file_name": r.file_name, "ok": r.ok,
             "rows_loaded": r.rows_loaded, "rows_skipped": r.rows_skipped, "rows_errors": r.rows_errors,
             "report": r.report} for r in repo.import_runs(session)]


# ---------------- mappings
@router.get("/mappings")
def mappings(session: Session = Depends(get_session)):
    cands = repo.candidates(session)
    out = []
    for i in repo.all_instruments(session):
        mine = [c for c in cands if c.instrument_id == i.id]
        kind = "SCHEME_CODE" if i.asset_type == "MF" else "ISIN"
        out.append({
            "instrument_id": i.id, "name": i.name, "symbol": i.symbol, "asset_type": i.asset_type,
            "exposure": i.exposure, "isin": i.isin, "scheme_code": i.scheme_code, "needed_kind": kind,
            "status": "CONFIRMED" if any(c.kind == kind and c.status == "CONFIRMED" for c in mine)
            else "PENDING" if any(c.kind == kind and c.status == "PENDING" for c in mine) else "NO_CANDIDATES",
            "candidates": [{"id": c.id, "kind": c.kind, "value": c.value, "label": c.label, "source": c.source,
                            "score": c.score, "status": c.status, "details": c.details,
                            "decided_at": as_utc(c.decided_at).isoformat() if c.decided_at else None} for c in mine],
        })
    return {"instruments": out,
            "pending": sum(1 for x in out if x["status"] != "CONFIRMED")}


def _bulk_plan(session: Session) -> dict:
    from app.resolve.bulk import plan

    rows = mappings(session)["instruments"]
    return plan([{"instrument_id": r["instrument_id"], "name": r["name"], "needed_kind": r["needed_kind"],
                  "confirmed": r["status"] == "CONFIRMED", "candidates": r["candidates"]} for r in rows])


@router.get("/mappings/exact-matches")
def mappings_exact_preview(session: Session = Depends(get_session)):
    """What "Confirm all exact matches" would confirm, and what is left for manual review (nothing is changed)."""
    return _bulk_plan(session)


class ExactConfirmIn(BaseModel):
    candidate_ids: list[int]


@router.post("/mappings/confirm-exact")
def mappings_confirm_exact(body: ExactConfirmIn, session: Session = Depends(get_session)):
    """Confirms only the listed candidates that are STILL in the safe set (recomputed here); others are skipped."""
    safe = {a["candidate_id"] for a in _bulk_plan(session)["apply"]}
    confirmed, skipped = [], []
    for cid in body.candidate_ids:
        if cid not in safe:
            skipped.append({"candidate_id": cid, "reason": "not (or no longer) an exact match; review it manually"})
            continue
        decide(session, cid, True)
        confirmed.append(cid)
    session.commit()
    if confirmed:
        try:
            from app.services.classification import refresh_classification

            refresh_classification(session)
            session.commit()
        except Exception:
            session.rollback()
    return {"confirmed": confirmed, "skipped": skipped, "remaining": _bulk_plan(session)}


@router.post("/mappings/resolve")
def mappings_resolve(session: Session = Depends(get_session)):
    return resolve_identifiers(session)


@router.post("/mappings/candidates/{cid:int}/confirm")
def confirm(cid: int, session: Session = Depends(get_session)):
    try:
        c = decide(session, cid, True)
    except KeyError:
        raise HTTPException(404, "candidate not found") from None
    return {"id": c.id, "status": c.status}


@router.post("/mappings/candidates/{cid:int}/reject")
def reject(cid: int, session: Session = Depends(get_session)):
    try:
        c = decide(session, cid, False)
    except KeyError:
        raise HTTPException(404, "candidate not found") from None
    return {"id": c.id, "status": c.status}


# ---------------- market data
@router.post("/market/refresh")
def market_refresh(session: Session = Depends(get_session)):
    return refresh_prices(session, trigger="manual")


@router.get("/market/status")
def market_status(session: Session = Depends(get_session)):
    runs = repo.refresh_runs(session, 5)
    mine = set(repo.instrument_security_map(session))  # refresh runs are global: show only this user's securities
    out = []
    for r in runs:
        results = [x for x in r.results if x.get("security_id") in mine]
        out.append({"id": r.id, "trigger": r.trigger, "started_at": as_utc(r.started_at).isoformat(),
                    "finished_at": as_utc(r.finished_at).isoformat() if r.finished_at else None,
                    "ok_count": sum(1 for x in results if x.get("ok")),
                    "error_count": sum(1 for x in results if not x.get("ok")), "results": results})
    return out


# ---------------- portfolio
@router.get("/portfolio/summary")
def portfolio_summary(session: Session = Depends(get_session)):
    return pf.summary(session)


@router.get("/holdings")
def holdings(session: Session = Depends(get_session)):
    return pf.holdings(session)


@router.get("/allocation")
def allocation(session: Session = Depends(get_session)):
    return pf.allocation(session)


@router.get("/xirr")
def xirr(session: Session = Depends(get_session)):
    return pf.xirr_report(session)


@router.get("/plan")
def plan(session: Session = Depends(get_session)):
    return pf.plan(session)


@router.get("/transactions")
def transactions(session: Session = Depends(get_session)):
    inst = {i.id: i for i in repo.all_instruments(session)}
    rows = sorted(repo.all_transactions(session), key=lambda t: (t.date, t.id), reverse=True)
    return [{"id": t.id, "date": t.date.isoformat(), "type": t.type, "instrument_id": t.instrument_id,
             "name": inst[t.instrument_id].name, "symbol": inst[t.instrument_id].symbol,
             "asset_type": inst[t.instrument_id].asset_type, "quantity": pf.s(t.quantity), "price": pf.s(t.price),
             "amount_paise": t.amount_paise, "charges_paise": t.charges_paise, "platform": t.platform,
             "notes": t.notes, "source": t.source, "source_row": t.source_row} for t in rows]


class TxnIn(BaseModel):
    date: str
    type: str
    instrument_id: int | None = None
    asset_type: str | None = None
    name: str | None = None
    symbol: str | None = None
    quantity: str | None = None
    price: str | None = None
    amount: str | None = None
    charges: str | None = None
    platform: str | None = None
    notes: str | None = None


@router.post("/transactions", status_code=201)
def add_transaction(body: TxnIn, session: Session = Depends(get_session)):
    from app.services.transactions import TxnValidationError, add_ui_transaction

    try:
        return add_ui_transaction(session, body.model_dump())
    except TxnValidationError as e:
        raise HTTPException(422, {"errors": e.errors}) from None


@router.delete("/transactions/{txn_id:int}")
def delete_transaction(txn_id: int, session: Session = Depends(get_session)):
    from app.services.transactions import TxnValidationError, delete_ui_transaction

    try:
        delete_ui_transaction(session, txn_id)
    except KeyError:
        raise HTTPException(404, "transaction not found") from None
    except TxnValidationError as e:
        raise HTTPException(409, str(e)) from None
    return {"deleted": txn_id}


@router.get("/instruments")
def instruments(session: Session = Depends(get_session)):
    return [{"instrument_id": i.id, "name": i.name, "symbol": i.symbol, "asset_type": i.asset_type,
             "platform": i.platform, "scheme_code": i.scheme_code} for i in repo.all_instruments(session)]


@router.get("/export.xlsx")
def export_xlsx(session: Session = Depends(get_session)):
    from app.services.export import build_workbook
    from app.timeutil import today_ist

    name = f"investment_tracker_export_{today_ist().isoformat()}.xlsx"
    return Response(build_workbook(session),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------------- simulator
@router.get("/simulator/options")
def simulator_options(session: Session = Depends(get_session)):
    hs, excluded = pf.sim_holdings(session)
    defaults = default_scenarios(hs, pf.plan_mf_fractions(session))
    return {
        "presets_rupees": PRESET_AMOUNTS_RUPEES,
        "assumptions": ASSUMPTIONS,
        "default_scenarios": [{"key": sc.key, "label": sc.label} for sc in defaults],
        "instruments": [{"instrument_id": h.instrument_id, "name": h.name, "short_name": h.short_name,
                         "asset_type": h.asset_type, "price": str(h.price)} for h in hs],
        "excluded": excluded,
    }


class SimRequest(BaseModel):
    amount: str  # rupees, e.g. "1000" or "1500.50"
    scenario_keys: list[str] | None = None  # e.g. ["mf:3", "mf_plan_split", "inst:1"]


@router.post("/simulator")
def simulator(req: SimRequest, session: Session = Depends(get_session)):
    try:
        amount_paise = rupees_to_paise(req.amount)
    except (InvalidOperation, ValueError):
        raise HTTPException(422, "amount must be a number of rupees") from None
    if amount_paise <= 0 or amount_paise > rupees_to_paise(Decimal("100000000")):
        raise HTTPException(422, "amount must be between ₹0.01 and ₹10,00,00,000")
    hs, excluded = pf.sim_holdings(session)
    if not hs:
        raise HTTPException(409, "No priced holdings yet: import the workbook and refresh prices first")
    by_key = {sc.key: sc for sc in default_scenarios(hs, pf.plan_mf_fractions(session))}
    by_key.update({f"inst:{h.instrument_id}": instrument_scenario(h) for h in hs})
    keys = req.scenario_keys or [k for k in by_key if k.startswith("mf") ]
    unknown = [k for k in keys if k not in by_key]
    if unknown:
        raise HTTPException(422, f"unknown scenario(s): {', '.join(unknown)}")
    from app.services.lookthrough import simulator_context

    result = simulate(hs, amount_paise, [by_key[k] for k in keys], simulator_context(session))
    result["excluded"] = excluded
    return result


# ---------------- snapshots / history / change log
@router.get("/snapshots")
def snapshots(session: Session = Depends(get_session)):
    from app.services.snapshots import list_snapshots, snapshot_dict

    return [snapshot_dict(p) for p in reversed(list_snapshots(session))]


@router.post("/snapshots")
def take_snapshot_now(session: Session = Depends(get_session)):
    from app.services.snapshots import take_snapshot

    res = take_snapshot(session, trigger="manual")
    if res is None:
        raise HTTPException(409, "No holdings yet: import the workbook first")
    return res


@router.get("/snapshots/series")
def snapshot_series(session: Session = Depends(get_session)):
    from app.services.snapshots import series

    return series(session)


@router.get("/compare")
def compare_endpoint(a: str, b: str = "live", session: Session = Depends(get_session)):
    from app.services.snapshots import compare_states

    try:
        return compare_states(session, a, b)
    except KeyError as e:
        raise HTTPException(404, f"No snapshot for {e.args[0]}") from None
    except ValueError:
        raise HTTPException(422, "Dates must be YYYY-MM-DD or 'live'") from None


@router.get("/changes")
def changes(limit: int = 200, kind: str | None = None, session: Session = Depends(get_session)):
    from sqlalchemy import select

    from app.models import ChangeLogEntry

    q = select(ChangeLogEntry).order_by(ChangeLogEntry.occurred_at.desc(), ChangeLogEntry.id.desc()).limit(min(limit, 1000))
    if kind:
        q = q.where(ChangeLogEntry.kind == kind)
    return [{"id": e.id, "occurred_at": as_utc(e.occurred_at).isoformat(), "kind": e.kind, "cause": e.cause,
             "instrument_id": e.instrument_id, "snapshot_date": e.snapshot_date.isoformat() if e.snapshot_date else None,
             "summary": e.summary, "details": e.details} for e in session.scalars(q)]


# ---------------- settings
@router.get("/settings")
def get_settings_all(session: Session = Depends(get_session)):
    from app.services.settings import TARGET_CLASSES, all_settings

    return {"sections": all_settings(session), "target_classes": TARGET_CLASSES}


@router.put("/settings/{section}")
def put_setting(section: str, value: dict, session: Session = Depends(get_session),
                user: CurrentUser = Depends(current_user)):
    from app.services.settings import PLATFORM_SECTIONS, SettingsError, put

    if section in PLATFORM_SECTIONS and not user.is_admin:
        raise HTTPException(403, "platform settings can be changed by the admin only")

    try:
        return {"section": section, "value": put(session, section, value)}
    except SettingsError as e:
        raise HTTPException(422, str(e)) from None


@router.delete("/settings/{section}")
def reset_setting(section: str, session: Session = Depends(get_session), user: CurrentUser = Depends(current_user)):
    from app.services.settings import PLATFORM_SECTIONS, SettingsError, reset

    if section in PLATFORM_SECTIONS and not user.is_admin:
        raise HTTPException(403, "platform settings can be changed by the admin only")

    try:
        reset(session, section)
    except SettingsError as e:
        raise HTTPException(404, str(e)) from None
    return {"section": section, "reset": True}


# ---------------- planning
def _rupees_opt(v: str | None, field: str) -> int | None:
    if v is None or str(v).strip() == "":
        return None
    try:
        p = rupees_to_paise(v)
    except (InvalidOperation, ValueError):
        raise HTTPException(422, f"{field} must be a number of rupees") from None
    if p < 0:
        raise HTTPException(422, f"{field} must not be negative")
    return p


class PlannerIn(BaseModel):
    budget: str | None = None
    picks: list[int] = []


@router.post("/planner")
def planner(body: PlannerIn, session: Session = Depends(get_session)):
    from app.services.planning import planner as run

    budget = _rupees_opt(body.budget, "budget")
    if budget is not None and (budget == 0 or budget > rupees_to_paise(Decimal("10000000"))):
        raise HTTPException(422, "budget must be between ₹0.01 and ₹1,00,00,000")
    return run(session, budget, body.picks)


class ProjectionIn(BaseModel):
    start: str | None = None
    monthly: str | None = None
    years: int | None = None
    step_up: str | None = None
    custom_rate: str | None = None


@router.post("/projection")
def projection(body: ProjectionIn, session: Session = Depends(get_session)):
    from app.services.planning import projection as run

    def dec(v, name, lo, hi):
        if v is None or str(v).strip() == "":
            return None
        try:
            d = Decimal(str(v))
        except InvalidOperation:
            raise HTTPException(422, f"{name} must be a number") from None
        if not (lo <= d <= hi):
            raise HTTPException(422, f"{name} must be between {lo} and {hi}")
        return d

    if body.years is not None and not 1 <= body.years <= 50:
        raise HTTPException(422, "years must be between 1 and 50")
    return run(session, _rupees_opt(body.start, "start"), _rupees_opt(body.monthly, "monthly"), body.years,
               dec(body.step_up, "step-up", 0, 50), dec(body.custom_rate, "custom rate", -50, 50))


@router.get("/emergency-fund")
def emergency_fund(session: Session = Depends(get_session)):
    from app.services.planning import emergency_fund as run

    return run(session)


# ---------------- Phase 3: classification, sectors, fundamentals, disclosures, look-through, health
@router.get("/classification")
def classification(session: Session = Depends(get_session)):
    from app.calc.allocation import OVERRIDABLE_CLASSES
    from app.services.classification import sectors_by_instrument
    from app.services.portfolio import inst_class

    secs = sectors_by_instrument(session)
    return {
        "asset_classes": OVERRIDABLE_CLASSES,
        "instruments": [{
            "instrument_id": i.id, "name": i.name, "symbol": i.symbol, "asset_type": i.asset_type,
            "asset_class": inst_class(i), "asset_class_override": i.asset_class_override,
            "etf_underlying": i.etf_underlying, "etf_underlying_key": i.etf_underlying_key, "region": i.region,
            "sector": secs[i.id].sector, "sector_origin": secs[i.id].origin, "sector_manual": secs[i.id].manual,
            "sector_source": secs[i.id].source,
            "sector_as_of": secs[i.id].as_of.isoformat() if secs[i.id].as_of else None,
        } for i in repo.all_instruments(session)],
    }


class ClassificationIn(BaseModel):
    sector: str | None = None
    asset_class: str | None = None
    region: str | None = None
    note: str | None = None


@router.put("/instruments/{iid:int}/classification")
def set_classification(iid: int, body: ClassificationIn, session: Session = Depends(get_session)):
    from app.services.classification import ClassificationError, set_overrides

    try:
        set_overrides(session, iid, sector=body.sector, asset_class=body.asset_class, region=body.region, note=body.note)
    except KeyError:
        raise HTTPException(404, "instrument not found") from None
    except ClassificationError as e:
        raise HTTPException(422, str(e)) from None
    return {"ok": True}


@router.delete("/instruments/{iid:int}/classification/{field}")
def clear_classification(iid: int, field: str, session: Session = Depends(get_session)):
    from app.services.classification import ClassificationError, clear_override

    try:
        clear_override(session, iid, field)
    except KeyError:
        raise HTTPException(404, "instrument not found") from None
    except ClassificationError as e:
        raise HTTPException(422, str(e)) from None
    return {"ok": True}


@router.post("/sectors/refresh")
def sectors_refresh(session: Session = Depends(get_session)):
    from app.services.classification import refresh_classification

    return refresh_classification(session)


@router.get("/sectors")
def sectors(session: Session = Depends(get_session)):
    from app.services.lookthrough import sectors_page

    return sectors_page(session)


@router.get("/fundamentals")
def fundamentals(session: Session = Depends(get_session)):
    from app.services.fundamentals import report

    return report(session)


@router.post("/fundamentals/refresh")
def fundamentals_refresh(session: Session = Depends(get_session)):
    from app.services.fundamentals import refresh_fundamentals

    return refresh_fundamentals(session)


class FactIn(BaseModel):
    value: str
    source_note: str
    as_of: str


@router.put("/facts/{iid:int}/{metric}")
def put_fact(iid: int, metric: str, body: FactIn, session: Session = Depends(get_session)):
    from datetime import date as _date

    from app.calc.fundamentals import ManualEntryError
    from app.services.fundamentals import set_manual

    try:
        as_of = _date.fromisoformat(body.as_of)
    except ValueError:
        raise HTTPException(422, "as_of must be YYYY-MM-DD") from None
    try:
        set_manual(session, iid, metric, body.value, body.source_note, as_of)
    except KeyError:
        raise HTTPException(404, "instrument not found") from None
    except ManualEntryError as e:
        raise HTTPException(422, str(e)) from None
    return {"ok": True}


@router.delete("/facts/{iid:int}/{metric}")
def delete_fact(iid: int, metric: str, session: Session = Depends(get_session)):
    from app.services.fundamentals import delete_manual

    delete_manual(session, iid, metric)
    return {"ok": True}


@router.post("/disclosures")
async def upload_disclosure(file: UploadFile = File(...), instrument_id: int = 0, kind: str = "AMC_DISCLOSURE",
                            amc: str | None = None, as_of: str | None = None, index_name: str | None = None,
                            session: Session = Depends(get_session)):
    from datetime import date as _date

    from app.disclosures.engine import DisclosureFormatError
    from app.services.disclosures import upload

    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File too large")
    try:
        d = _date.fromisoformat(as_of) if as_of else None
    except ValueError:
        raise HTTPException(422, "as_of must be YYYY-MM-DD") from None
    try:
        return upload(session, data, Path(file.filename or "upload").name, instrument_id, kind, amc or None, d,
                      index_name)
    except DisclosureFormatError as e:
        raise HTTPException(422, str(e)) from None


@router.get("/disclosures")
def disclosures(session: Session = Depends(get_session)):
    from app.disclosures.engine import LAYOUTS
    from app.services.disclosures import list_disclosures

    return {"disclosures": list_disclosures(session),
            "parsers": [{"key": k, "label": l.label} for k, l in LAYOUTS.items()]}


@router.delete("/disclosures/{did:int}")
def delete_disclosure(did: int, session: Session = Depends(get_session)):
    from app.services.disclosures import delete

    try:
        delete(session, did)
    except KeyError:
        raise HTTPException(404, "disclosure not found") from None
    return {"deleted": did}


@router.get("/lookthrough")
def lookthrough(session: Session = Depends(get_session)):
    from app.services.lookthrough import lookthrough as run

    return run(session)


@router.get("/overlap")
def overlap(session: Session = Depends(get_session)):
    from app.services.lookthrough import overlap as run

    return run(session)


@router.get("/health-check")
def portfolio_health(session: Session = Depends(get_session)):
    from app.services.health import health as run

    return run(session)


# ---------------- Phase 4: news, macro, AI analysis, journal, alerts
@router.get("/news")
def news_feed(isin: str | None = None, category: str | None = None, days: int = 30,
              session: Session = Depends(get_session)):
    from app.services.news import feed

    return feed(session, isin or None, category or None, max(1, min(days, 90)))


@router.get("/news/recent")
def news_recent(session: Session = Depends(get_session)):
    from app.services.news import recent

    return recent(session)


@router.post("/news/refresh")
def news_refresh(session: Session = Depends(get_session)):
    from app.services.alerts import evaluate_alerts
    from app.services.news import refresh_news

    rep = refresh_news(session)
    try:
        rep["alerts_created"] = evaluate_alerts(session)["created"]
    except Exception:
        rep["alerts_created"] = 0
    return rep


@router.get("/macro")
def macro(session: Session = Depends(get_session)):
    from app.services.macro import sensitivity_page, snapshot

    return {"snapshot": snapshot(session), **sensitivity_page(session)}


@router.post("/macro/refresh")
def macro_refresh(session: Session = Depends(get_session)):
    from app.services.macro import refresh_macro

    return refresh_macro(session)


class MacroIn(BaseModel):
    value: str
    source_note: str
    as_of: str
    label: str | None = None
    unit: str | None = None


@router.put("/macro/{key}")
def macro_manual(key: str, body: MacroIn, session: Session = Depends(get_session), _admin: CurrentUser = Depends(require_admin)):
    from datetime import date as _date

    from app.services.macro import MacroError, set_manual

    try:
        as_of = _date.fromisoformat(body.as_of)
    except ValueError:
        raise HTTPException(422, "as_of must be YYYY-MM-DD") from None
    if not key.replace("_", "").isalnum() or len(key) > 50:
        raise HTTPException(422, "key must be letters, digits and underscores")
    try:
        set_manual(session, key, body.label, body.value, body.unit, body.source_note, as_of)
    except MacroError as e:
        raise HTTPException(422, str(e)) from None
    return {"ok": True}


@router.delete("/macro/{key}")
def macro_delete(key: str, session: Session = Depends(get_session), _admin: CurrentUser = Depends(require_admin)):
    from app.services.macro import delete_manual

    delete_manual(session, key)
    return {"ok": True}


class TagsIn(BaseModel):
    tags: list[str]
    note: str | None = None


@router.put("/sensitivities/{sector}")
def put_sensitivity(sector: str, body: TagsIn, session: Session = Depends(get_session)):
    from app.services.macro import MacroError, set_tags

    try:
        set_tags(session, sector, body.tags, body.note)
    except MacroError as e:
        raise HTTPException(422, str(e)) from None
    return {"ok": True}


@router.get("/live")
def live(session: Session = Depends(get_session)):
    from app.services.live import live_view, mark_viewer

    from app.services import settings as st

    if st.get(session, "live")["enabled"]:
        mark_viewer()  # the shared poller runs only while someone with live prices on is looking
    return live_view(session)


@router.post("/live/refresh")
def live_refresh(session: Session = Depends(get_session)):
    """Explicit manual refresh: allowed outside market hours too (rate-limited)."""
    from app.services.live import live_view, mark_viewer, poll_cycle

    mark_viewer()
    cycle = poll_cycle(session, manual=True)
    return {"cycle": cycle, "view": live_view(session)}


class LlmTestIn(BaseModel):
    model: str | None = None


@router.post("/llm/test")
def llm_test(body: LlmTestIn | None = None, session: Session = Depends(get_session)):
    from app.services.analysis import test_connection

    return test_connection(session, model=body.model if body else None)


@router.get("/analysis")
def analysis_cards(session: Session = Depends(get_session)):
    from app.services.analysis import cards

    return cards(session)


def _llm_call(fn):
    from app.llm.inputs import InputError
    from app.llm.provider import LLMUnavailable

    try:
        return fn()
    except InputError as e:
        raise HTTPException(422, str(e)) from None
    except LLMUnavailable as e:
        raise HTTPException(409, str(e)) from None


@router.post("/analysis/fund/{iid:int}")
def analysis_fund(iid: int, refresh: bool = False, session: Session = Depends(get_session)):
    from app.services.analysis import analyze_fund

    out = _llm_call(lambda: analyze_fund(session, iid, refresh=refresh))
    return out


@router.post("/analysis/portfolio")
def analysis_portfolio(refresh: bool = False, session: Session = Depends(get_session)):
    from app.services.analysis import analyze_portfolio

    return _llm_call(lambda: analyze_portfolio(session, refresh=refresh))


@router.get("/analysis/portfolio/preview")
def analysis_portfolio_preview(session: Session = Depends(get_session)):
    from app.services.analysis import preview

    return _llm_call(lambda: preview(session, None, "portfolio"))


@router.get("/analysis/sent/{aid:int}")
def analysis_sent_any(aid: int, session: Session = Depends(get_session)):
    from app.llm.prompts import KINDS
    from app.models import LlmAnalysis

    a = session.get(LlmAnalysis, aid)
    if a is None:
        raise HTTPException(404, "analysis not found")
    return {"kind": a.kind, "model": a.model, "requested_model": a.requested_model, "prompt_version": a.prompt_version,
            "system": KINDS[a.kind]["system"], "input": a.input_json}


@router.post("/analysis/{iid:int}")
def analysis_run(iid: int, refresh: bool = False, session: Session = Depends(get_session)):
    from app.llm.inputs import InputError
    from app.llm.provider import LLMUnavailable
    from app.services.analysis import analyze

    try:
        return analyze(session, iid, refresh=refresh)
    except InputError as e:
        raise HTTPException(422, str(e)) from None
    except LLMUnavailable as e:
        session.commit()  # keep the call log even when the provider failed
        raise HTTPException(409, str(e)) from None


@router.get("/analysis/{iid:int}/preview")
def analysis_preview(iid: int, kind: str = "stock", session: Session = Depends(get_session)):
    from app.llm.inputs import InputError
    from app.services.analysis import preview

    if kind not in ("stock", "fund"):
        raise HTTPException(422, "kind must be stock or fund")
    try:
        return preview(session, iid, kind)
    except InputError as e:
        raise HTTPException(422, str(e)) from None


@router.get("/analysis/{iid:int}/sent/{aid:int}")
def analysis_sent(iid: int, aid: int, session: Session = Depends(get_session)):
    from app.llm.prompts import SYSTEM_PROMPT
    from app.models import LlmAnalysis

    a = session.get(LlmAnalysis, aid)
    if a is None or a.instrument_id != iid:
        raise HTTPException(404, "analysis not found")
    note = None if a.prompt_version else "prompt version unknown"
    return {"model": a.model, "prompt_version": a.prompt_version, "system": SYSTEM_PROMPT, "input": a.input_json,
            "note": note}


@router.post("/news/suggest-categories")
def news_suggest(session: Session = Depends(get_session)):
    from app.llm.provider import LLMUnavailable
    from app.services.analysis import suggest_categories

    try:
        return suggest_categories(session)
    except LLMUnavailable as e:
        raise HTTPException(409, str(e)) from None


@router.get("/llm/status")
def llm_status(session: Session = Depends(get_session)):
    from app.services.analysis import gate, usage

    return {"gate": gate(session), "usage": usage(session)}


@router.get("/journal")
def journal_page(session: Session = Depends(get_session)):
    from app.services.journal import journal

    return journal(session)


class ThesisIn(BaseModel):
    why: str
    change_view: str
    horizon: str
    review_date: str | None = None
    linked_txn_ids: list[int] = []
    linked_change_ids: list[int] = []


@router.post("/journal/{iid:int}", status_code=201)
def journal_add(iid: int, body: ThesisIn, session: Session = Depends(get_session)):
    from datetime import date as _date

    from app.services.journal import JournalError, add_entry

    try:
        rd = _date.fromisoformat(body.review_date) if body.review_date else None
    except ValueError:
        raise HTTPException(422, "review_date must be YYYY-MM-DD") from None
    try:
        return add_entry(session, iid, body.why, body.change_view, body.horizon, rd, body.linked_txn_ids,
                         body.linked_change_ids)
    except JournalError as e:
        raise HTTPException(422, str(e)) from None


@router.get("/journal/{iid:int}/history")
def journal_history(iid: int, session: Session = Depends(get_session)):
    from app.services.journal import history

    return history(session, iid)


class OptIn(BaseModel):
    send_to_llm: bool


@router.put("/journal/{iid:int}/optin")
def journal_optin(iid: int, body: OptIn, session: Session = Depends(get_session)):
    from app.services.journal import set_optin

    set_optin(session, iid, body.send_to_llm)
    return {"ok": True}


@router.get("/strategy")
def strategy_view(since: str, session: Session = Depends(get_session)):
    from datetime import date as _date

    from app.services.journal import strategy

    try:
        d = _date.fromisoformat(since)
    except ValueError:
        raise HTTPException(422, "since must be YYYY-MM-DD") from None
    return strategy(session, d)


@router.get("/alerts")
def alerts_list(unread_only: bool = False, session: Session = Depends(get_session)):
    from app.services.alerts import list_alerts

    return list_alerts(session, unread_only)


@router.post("/alerts/evaluate")
def alerts_evaluate(session: Session = Depends(get_session)):
    from app.services.alerts import evaluate_alerts

    return evaluate_alerts(session)


@router.post("/alerts/{aid:int}/read")
def alerts_read(aid: int, session: Session = Depends(get_session)):
    from app.services.alerts import mark_read

    try:
        mark_read(session, aid)
    except KeyError:
        raise HTTPException(404, "alert not found") from None
    return {"ok": True}


# ---------------- Phase 5
@router.get("/monthly-update")
def monthly_update_view(session: Session = Depends(get_session)):
    from app.services.monthly import monthly_update

    return monthly_update(session)


@router.get("/valuation")
def valuation_all(session: Session = Depends(get_session)):
    from app.services.valuation import overview

    return overview(session)


@router.get("/valuation/{iid:int}")
def valuation_one(iid: int, session: Session = Depends(get_session)):
    from app.services.valuation import stock_view

    if repo.get_instrument(session, iid) is None:
        raise HTTPException(404, "instrument not found")
    return stock_view(session, iid)


class PeersIn(BaseModel):
    symbols: list[str]
    note: str | None = None


@router.put("/peers/{iid:int}")
def peers_set(iid: int, body: PeersIn, session: Session = Depends(get_session)):
    from app.services.valuation import PeerError, set_peers

    try:
        row = set_peers(session, iid, body.symbols, body.note)
    except PeerError as e:
        raise HTTPException(422, str(e)) from None
    return {"symbols": row.symbols, "note": row.note}


@router.post("/peers/refresh")
def peers_refresh(session: Session = Depends(get_session)):
    from app.services.valuation import refresh

    return refresh(session, own=False)


@router.get("/qualitative/{iid:int}")
def qualitative_history(iid: int, session: Session = Depends(get_session)):
    from app.services.qualitative import MOAT_TYPES, history

    return {"moat_types": MOAT_TYPES, "history": history(session, iid)}


class QualIn(BaseModel):
    moat_type: str
    moat_note: str
    capital_allocation_note: str
    source_note: str
    as_of: str
    thesis_entry_id: int | None = None


@router.post("/qualitative/{iid:int}", status_code=201)
def qualitative_add(iid: int, body: QualIn, session: Session = Depends(get_session)):
    from datetime import date as _date

    from app.services.qualitative import QualitativeError, add

    try:
        d = _date.fromisoformat(body.as_of)
    except ValueError:
        raise HTTPException(422, "as_of must be YYYY-MM-DD") from None
    try:
        return add(session, iid, body.moat_type, body.moat_note, body.capital_allocation_note, body.source_note, d,
                   body.thesis_entry_id)
    except QualitativeError as e:
        raise HTTPException(422, str(e)) from None


@router.get("/source-health")
def source_health_view(session: Session = Depends(get_session)):
    from app.services.source_health import summary

    return {"sources": summary(session), "note": "Last 30 days, one cell per day: ok / failed / mixed / none."}


# ---------------- Phase 6: account (self-service), onboarding, admin
@router.get("/me")
def me(user: CurrentUser = Depends(current_user), session: Session = Depends(get_session)):
    from sqlalchemy import func as sa_func, select as sa_select

    from app.models import Transaction
    from app.services.analysis import usage

    has_data = (session.scalar(sa_select(sa_func.count()).select_from(Transaction)) or 0) > 0
    from app.services import settings as st

    chosen = st.get(session, "ui")["simple_mode"]
    return {"id": user.id, "email": user.email, "role": user.role, "is_admin": user.is_admin,
            "has_data": has_data, "ai": usage(session),
            "simple_mode": (not user.is_admin) if chosen is None else chosen, "simple_mode_chosen": chosen}


@router.get("/onboarding/template.xlsx")
def onboarding_template(_user: CurrentUser = Depends(current_user)):
    from app.services.template import build_template

    return Response(build_template(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="investment_tracker_template.xlsx"'})


class DeleteMeIn(BaseModel):
    confirm: str


@router.delete("/me")
def delete_me(body: DeleteMeIn, user: CurrentUser = Depends(current_user)):
    """Delete my account and all my data. The body must repeat my email (typed confirmation)."""
    from app.db import session_scope
    from app.services.accounts import delete_user_data

    from app.services import ops

    if body.confirm.strip().lower() != user.email.lower():
        raise HTTPException(422, "type your email exactly to confirm")
    with session_scope(system=True) as s:
        res = delete_user_data(s, user.id, remove_account=True)
        ops.audit(s, None, "account_self_deleted", target_user_id=user.id, rows=sum(res["deleted_rows"].values()))
        return res


class OwnKeyIn(BaseModel):
    key: str | None = None


@router.put("/me/ai-key")
def put_own_key(body: OwnKeyIn, user: CurrentUser = Depends(current_user)):
    from app.crypto import CryptoUnavailable
    from app.db import session_scope
    from app.services.accounts import AccountError, set_own_key

    try:
        with session_scope(system=True) as s:
            return set_own_key(s, user.id, body.key)
    except (AccountError, CryptoUnavailable) as e:
        raise HTTPException(422, str(e)) from None


@router.get("/admin/users")
def admin_users(session: Session = Depends(get_admin_session)):
    from app.services.accounts import list_users
    from app.services.analysis import global_calls_this_month
    from app.services import settings as st

    return {"users": list_users(session),
            "global_ai": {"calls_this_month": global_calls_this_month(),
                          "cap": st.get(session, "llm_platform")["global_monthly_cap"]}}


class InviteIn(BaseModel):
    email: str
    send_email: bool = True


@router.post("/admin/invites", status_code=201)
def admin_invite(body: InviteIn, session: Session = Depends(get_admin_session)):
    from app.services import ops
    from app.services.accounts import AccountError, invite

    try:
        res = invite(session, body.email, session.info["admin_user_id"], body.send_email)
        ops.audit(session, session.info["admin_user_id"], "invite_added", email_ref=ops.email_ref(res["email"]),
                  email_sent=res["invite_email_sent"])
        return res
    except AccountError as e:
        raise HTTPException(422, str(e)) from None


@router.delete("/admin/invites/{email}")
def admin_uninvite(email: str, session: Session = Depends(get_admin_session)):
    from app.services import ops
    from app.services.accounts import uninvite

    uninvite(session, email, session.info["admin_user_id"])
    ops.audit(session, session.info["admin_user_id"], "invite_removed", email_ref=ops.email_ref(email))
    return {"removed": True}


class UserAiIn(BaseModel):
    ai_enabled: bool
    ai_monthly_cap: int | None = None


@router.put("/admin/users/{user_id:int}/ai")
def admin_user_ai(user_id: int, body: UserAiIn, session: Session = Depends(get_admin_session)):
    from app.services import ops
    from app.services.accounts import AccountError, set_ai

    try:
        res = set_ai(session, user_id, body.ai_enabled, body.ai_monthly_cap)
        ops.audit(session, session.info["admin_user_id"], "user_ai_changed", target_user_id=user_id,
                  enabled=res["ai_enabled"], cap=res["ai_monthly_cap"])
        return res
    except AccountError as e:
        raise HTTPException(404, str(e)) from None


class AdminDeleteIn(BaseModel):
    confirm: str
    remove_account: bool = True


@router.delete("/admin/users/{user_id:int}")
def admin_delete_user(user_id: int, body: AdminDeleteIn, session: Session = Depends(get_admin_session)):
    from app.models import User
    from app.services.accounts import AccountError, delete_user_data

    u = session.get(User, user_id)
    if u is None:
        raise HTTPException(404, "no such user")
    if u.id == session.info["admin_user_id"]:
        raise HTTPException(422, "use Account › Delete my account for yourself")
    if body.confirm.strip().lower() != u.email.lower():
        raise HTTPException(422, "type the user's email exactly to confirm")
    from app.services import ops

    try:
        res = delete_user_data(session, user_id, remove_account=body.remove_account)
    except AccountError as e:
        raise HTTPException(404, str(e)) from None
    ops.audit(session, session.info["admin_user_id"], "user_deleted", target_user_id=user_id,
              account_removed=body.remove_account, rows=sum(res["deleted_rows"].values()))
    return res


# ---------------- Phase 6c: feedback
class FeedbackIn(BaseModel):
    text: str
    page: str | None = None


@router.get("/feedback/info")
def feedback_info(_user: CurrentUser = Depends(current_user)):
    from app.services.feedback import MAX_CHARS, NOTE, RATE_PER_DAY, RATE_PER_HOUR

    return {"max_chars": MAX_CHARS, "note": NOTE, "per_hour": RATE_PER_HOUR, "per_day": RATE_PER_DAY}


@router.post("/feedback", status_code=201)
def send_feedback(body: FeedbackIn, user: CurrentUser = Depends(current_user)):
    """Store feedback. Its own transaction, so a failure at commit is caught here too: the text never reaches an
    error log or Sentry (app/services/feedback.py)."""
    from app.db import session_scope
    from app.services.feedback import FeedbackError, FeedbackStoreError, submit

    try:
        with session_scope(user_id=user.id) as s:
            return submit(s, user.id, body.page, body.text)
    except FeedbackError as e:
        raise HTTPException(e.status, str(e)) from None
    except FeedbackStoreError:
        raise HTTPException(503, "Could not store your feedback just now; please try again later.") from None
    except Exception:  # commit failed: same treatment, never chained
        raise HTTPException(503, "Could not store your feedback just now; please try again later.") from None


@router.get("/admin/feedback")
def admin_feedback(page: str | None = None, since: str | None = None, until: str | None = None,
                   status: str = "open", session: Session = Depends(get_admin_session)):
    from datetime import date as _date

    from app.services.feedback import list_all

    if status not in ("open", "done", "all"):
        raise HTTPException(422, "status must be open, done or all")
    try:
        d1 = _date.fromisoformat(since) if since else None
        d2 = _date.fromisoformat(until) if until else None
    except ValueError:
        raise HTTPException(422, "dates must be YYYY-MM-DD") from None
    return list_all(session, page=page, since=d1, until=d2, status=status)


class FeedbackDoneIn(BaseModel):
    done: bool = True


@router.put("/admin/feedback/{fid:int}/done")
def admin_feedback_done(fid: int, body: FeedbackDoneIn, session: Session = Depends(get_admin_session)):
    from app.services.feedback import FeedbackError, set_done

    try:
        return set_done(session, fid, body.done, session.info["admin_user_id"])
    except FeedbackError as e:
        raise HTTPException(e.status, str(e)) from None


# ---------------- Phase 6c: kill switches (admin, audit-logged; read on every request: no redeploy needed)
@router.get("/admin/ops")
def admin_ops(session: Session = Depends(get_admin_session)):
    from app.services import ops

    return {"switches": ops.switches(session), "messages": ops.MESSAGES, "audit": ops.recent_audit(session)}


class OpsIn(BaseModel):
    model_config = {"extra": "forbid"}  # a typo must not look like a switch that was set

    new_signins_off: bool | None = None
    members_paused: bool | None = None
    ai_off: bool | None = None


@router.put("/admin/ops")
def admin_ops_set(body: OpsIn, session: Session = Depends(get_admin_session)):
    from app.services import ops

    return {"switches": ops.set_switches(session, body.model_dump(exclude_none=True), session.info["admin_user_id"])}


class DisabledIn(BaseModel):
    disabled: bool


@router.put("/admin/users/{user_id:int}/disabled")
def admin_user_disabled(user_id: int, body: DisabledIn, session: Session = Depends(get_admin_session)):
    from app.services import ops

    try:
        return ops.set_disabled(session, user_id, body.disabled, session.info["admin_user_id"])
    except ops.OpsError as e:
        raise HTTPException(404 if "no such" in str(e) else 422, str(e)) from None
