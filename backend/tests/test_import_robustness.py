"""The importer never raises: a workbook it cannot handle gives a readable, row-numbered report (HTTP 200 with
`fatal` or row errors), never an unhandled exception (HTTP 500)."""

from __future__ import annotations

import openpyxl
from sqlalchemy import func, select

from app.importer import run
from app.importer.run import import_workbook, preview_workbook
from app.models import ImportRun, Transaction
from tests.conftest import base_txn_rows, write_workbook


def count(s, m):
    return s.scalar(select(func.count()).select_from(m))


def test_unknown_columns_and_sheets_are_reported_not_fatal(session, tmp_path):
    path = write_workbook(tmp_path / "b.xlsx")
    wb = openpyxl.load_workbook(path)
    wb["holdings_fallback"].cell(row=1, column=11).value = "current_value"
    wb["transactions"].cell(row=1, column=14).value = "Broker Ref"
    wb.create_sheet("current_snapshot").append(["as_of_date", "name", "current_value"])
    wb.save(path)
    r = preview_workbook(session, path)
    assert r["ok"] and not r["fatal"]
    assert r["ignored_columns"] == {"transactions": ["Broker Ref"], "holdings_fallback": ["current_value"]}
    assert r["ignored_sheets"] == ["current_snapshot"]
    assert "ignored column(s) not used by the importer: current_value" in run.format_report(r)


def test_dates_as_text_in_other_formats_are_row_errors(session, tmp_path):
    rows = base_txn_rows()
    rows[0][0] = "03/10/2026"
    rows[1][0] = "3 Oct 2026"
    r = preview_workbook(session, write_workbook(tmp_path / "b.xlsx", txn_rows=rows))
    errs = r["transactions"]["errors"]
    assert sorted(e["row"] for e in errs) == [2, 3] and all(e["field"] == "date" for e in errs)


def test_a_crash_in_a_monthly_plan_row_is_a_row_error(session, tmp_path, monkeypatch):
    real = run.parse_plan

    def flaky(row_no, r):
        if row_no == 3:
            raise TypeError("boom")
        return real(row_no, r)

    monkeypatch.setattr(run, "parse_plan", flaky)
    r = preview_workbook(session, write_workbook(tmp_path / "b.xlsx"))
    assert [e["row"] for e in r["monthly_plan"]["errors"]] == [3]
    assert "TypeError" in r["monthly_plan"]["errors"][0]["message"]


def test_a_crash_while_reading_a_sheet_is_fatal_and_names_the_sheet(session, tmp_path, monkeypatch):
    real = run._rows

    def broken(ws):
        if ws.title == "holdings_fallback":
            raise KeyError("x")
        return real(ws)

    monkeypatch.setattr(run, "_rows", broken)
    r = import_workbook(session, write_workbook(tmp_path / "b.xlsx"))
    assert not r["ok"] and r["failed_stage"] == "parse"
    assert any("holdings_fallback" in f and "KeyError" in f for f in r["fatal"])
    assert count(session, Transaction) == 0


def test_a_crash_while_writing_rolls_back_and_is_fatal(session, tmp_path, monkeypatch):
    real = run._sync

    def broken(session_, report, *a, **k):
        real(session_, report, *a, **k)  # rows added and flushed ...
        raise RuntimeError("database went away")  # ... then a failure

    monkeypatch.setattr(run, "_sync", broken)
    r = import_workbook(session, write_workbook(tmp_path / "b.xlsx"))
    assert not r["ok"] and r["failed_stage"] == "write"
    assert any("nothing was imported" in f and "RuntimeError" in f for f in r["fatal"])
    session.commit()
    assert count(session, Transaction) == 0  # the partial write was rolled back
    assert count(session, ImportRun) == 1  # the failed run is in the history


def test_api_returns_a_readable_report_not_a_500(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app import db
    from app.config import get_settings
    from app.main import app

    db.configure(f"sqlite:///{tmp_path / 'r.db'}")
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    monkeypatch.setattr(run, "parse_txn", lambda *a: (_ for _ in ()).throw(ValueError("bad")))
    with TestClient(app) as c:
        data = write_workbook(tmp_path / "b.xlsx").read_bytes()
        r = c.post("/api/import/preview", files={"file": ("b.xlsx", data, "application/octet-stream")})
    assert r.status_code == 200
    errs = r.json()["report"]["transactions"]["errors"]
    assert len(errs) == 19 and errs[0]["row"] == 2
