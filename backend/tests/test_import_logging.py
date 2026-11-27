"""Every import request leaves one `import_stage` line that is enough to trace a failure: request id, operation,
stage, outcome, HTTP status, file size, row and error counts, duration. Never names, amounts, dates or notes."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from app.logging_config import KeyValueFormatter
from tests.conftest import base_txn_rows, write_workbook

PRIVATE = ["Larsen", "Reliance", "HDFC Mid Cap", "3768", "1193.8", "Opening balance", "2026-10-03", "book-name-4f2a"]


@pytest.fixture
def api(tmp_path, monkeypatch, caplog):
    from app import db
    from app.config import get_settings
    from app.main import app
    import app.api.routes as routes

    db.configure(f"sqlite:///{tmp_path / 'l.db'}")
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    monkeypatch.setattr(routes, "resolve_identifiers", lambda s: {"created": 0, "errors": [], "summary": "x"})
    monkeypatch.setattr("app.services.classification.refresh_classification", lambda s: {"summary": "x"})
    caplog.set_level(logging.DEBUG)
    with TestClient(app) as c:
        yield c


def stage_lines(caplog) -> list[str]:
    return [KeyValueFormatter().format(r) for r in caplog.records if r.getMessage() == "import_stage"]


def test_preview_and_confirm_are_traceable_without_private_values(api, tmp_path, caplog):
    data = write_workbook(tmp_path / "b.xlsx").read_bytes()
    p = api.post("/api/import/preview", files={"file": ("book-name-4f2a.xlsx", data, "application/octet-stream")})
    rid_p = p.headers["x-request-id"]
    c = api.post("/api/import/confirm", json={"token": p.json()["token"]})
    rid_c = c.headers["x-request-id"]
    lines = stage_lines(caplog)
    prev = [ln for ln in lines if "op=preview" in ln]
    conf = [ln for ln in lines if "op=confirm" in ln]
    res = [ln for ln in lines if "op=resolve" in ln]
    assert len(prev) == 1 and f"rid={rid_p}" in prev[0]
    for field in ("stage=done", "outcome=ok", "status=200", f"file_bytes={len(data)}", "rows=19", "errors=0",
                  "duration_ms="):
        assert field in prev[0], (field, prev[0])
    assert len(conf) == 1 and f"rid={rid_c}" in conf[0] and "outcome=ok" in conf[0]
    assert len(res) == 1 and f"rid={rid_c}" in res[0]  # the background step carries the Confirm request id
    leaked = [(v, ln) for ln in lines for v in PRIVATE if v in ln]
    assert leaked == []


def test_a_refused_upload_logs_the_upload_stage(api, caplog):
    r = api.post("/api/import/preview", files={"file": ("book.xlsx", b"not a zip", "application/octet-stream")})
    assert r.status_code == 400
    (line,) = stage_lines(caplog)
    assert "op=preview" in line and "stage=upload" in line and "outcome=rejected" in line and "status=400" in line
    assert "file_bytes=9" in line


def test_row_errors_and_fatal_are_distinguished(api, tmp_path, caplog):
    rows = base_txn_rows()
    rows[0][1] = "HOLD"
    api.post("/api/import/preview", files={"file": ("b.xlsx", write_workbook(tmp_path / "e.xlsx", txn_rows=rows)
                                                   .read_bytes())})
    api.post("/api/import/preview", files={"file": ("b.xlsx", write_workbook(tmp_path / "f.xlsx",
                                                                            sheets=["transactions"]).read_bytes())})
    a, b = stage_lines(caplog)
    assert "outcome=row_errors" in a and "errors=1" in a and "stage=done" in a
    assert "outcome=fatal" in b and "stage=parse" in b and "HOLD" not in a
