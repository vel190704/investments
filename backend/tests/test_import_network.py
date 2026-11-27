"""The import request path never waits on the network (Render Free: 0.1 CPU; NSE/AMFI can hang from cloud IPs).

Preview is offline; Confirm applies the file and answers, and identifier matching + classification (which download
the NSE lists and AMFI NAVAll.txt) run afterwards as a background task. A slow or unreachable source must not
delay or fail the request."""

from __future__ import annotations

import time

import httpx
import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from tests.conftest import write_workbook


def _hanging_get(*a, **k):
    time.sleep(2)  # stands in for a 30 s connect timeout per download
    raise httpx.ConnectTimeout("timed out")


@pytest.fixture
def api(tmp_path, monkeypatch):
    from app import db
    from app.config import get_settings
    from app.main import app

    db.configure(f"sqlite:///{tmp_path / 'n.db'}")
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)  # empty download cache, like a fresh Render instance
    with TestClient(app) as c:
        yield c


def _preview(c, path):
    with open(path, "rb") as f:
        r = c.post("/api/import/preview", files={"file": ("book.xlsx", f, "application/octet-stream")})
    assert r.status_code == 200, r.text
    return r.json()


def test_preview_makes_no_network_call(api, tmp_path, monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("network call during preview")

    monkeypatch.setattr("app.resolve.sources.httpx.get", no_network)
    p = _preview(api, write_workbook(tmp_path / "b.xlsx"))
    assert p["report"]["ok"] and len(p["report"]["transactions"]["added_rows"]) == 19


def test_confirm_handler_returns_without_network_and_defers_matching(api, tmp_path, monkeypatch):
    """Call the route function itself: whatever it does before returning is what the browser waits for."""
    from app import db
    from app.api import routes
    from app.models import ImportPreview
    from tests.conftest import make_user

    token = _preview(api, write_workbook(tmp_path / "b.xlsx"))["token"]
    calls = []

    def hanging(*a, **k):
        calls.append(time.perf_counter())
        return _hanging_get()

    monkeypatch.setattr("app.resolve.sources.httpx.get", hanging)
    tasks = BackgroundTasks()
    uid = make_user()
    with db.session_scope(user_id=uid) as s:
        assert s.query(ImportPreview).count() == 1
        t0 = time.perf_counter()
        out = routes.import_confirm(routes.ConfirmIn(token=token), tasks, s)
        elapsed = time.perf_counter() - t0
    assert calls == [], "the request path downloaded something"
    assert elapsed < 1.5
    assert out["report"]["ok"] and out["report"]["transactions"]["inserted"] == 19
    assert out["resolution"]["background"] is True and "background" in out["resolution"]["summary"]
    assert len(tasks.tasks) == 1
    # the deferred task tolerates the hanging sources: it records the problem and never raises
    tasks.tasks[0].func(*tasks.tasks[0].args, **tasks.tasks[0].kwargs)
    assert calls, "the background task should try the downloads"


def test_confirm_over_http_is_fast_when_sources_hang(api, tmp_path, monkeypatch):
    """End to end: the response arrives (TestClient runs the background task before returning, so this measures
    the whole thing) and the import is applied even though every download times out."""
    token = _preview(api, write_workbook(tmp_path / "b.xlsx"))["token"]
    monkeypatch.setattr("app.resolve.sources.httpx.get", _hanging_get)
    r = api.post("/api/import/confirm", json={"token": token})
    assert r.status_code == 200 and r.json()["report"]["ok"]
    assert len(api.get("/api/transactions").json()) == 19


def test_legacy_upload_route_also_defers_matching(api, tmp_path, monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("network call in the request path")

    from app.api import routes

    seen = []
    monkeypatch.setattr(routes, "_resolve_after_import", lambda uid, rid: seen.append(uid))
    monkeypatch.setattr("app.resolve.sources.httpx.get", no_network)
    with open(write_workbook(tmp_path / "b.xlsx"), "rb") as f:
        r = api.post("/api/import", files={"file": ("book.xlsx", f, "application/octet-stream")})
    assert r.status_code == 200 and r.json()["resolution"]["background"] is True
    assert len(seen) == 1


def test_preview_is_committed_before_the_response_is_sent(api, tmp_path):
    """FastAPI closes request-scoped yield dependencies (our session) only after the response is sent, so a Confirm
    sent right after the preview answer (fast tap, slow 0.1 CPU server) found no preview and got a 404. Measured
    against the image under --cpus 0.1. The handler must commit itself."""
    import asyncio
    import io

    from starlette.datastructures import Headers, UploadFile

    from app import db
    from app.api import routes
    from app.models import ImportPreview
    from tests.conftest import make_user

    data = write_workbook(tmp_path / "b.xlsx").read_bytes()
    up = UploadFile(io.BytesIO(data), filename="b.xlsx", headers=Headers({"content-type": "application/octet-stream"}))
    uid = make_user()
    s = db.session_scope(user_id=uid).__enter__()  # the request's session, left open like the dependency does
    try:
        out = asyncio.run(routes.import_preview(up, s))
        with db.session_scope(user_id=uid) as other:  # what a concurrent Confirm request would see
            assert other.query(ImportPreview).filter_by(token=out["token"]).count() == 1
    finally:
        s.close()
