"""Upload checks before parsing: the file's bytes decide, not the browser's content type (Android browsers and cloud
pickers send application/octet-stream or nothing). Every refusal is a 4xx with a reason and the request id."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import write_workbook

XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def api(tmp_path, monkeypatch):
    from app import db
    from app.config import get_settings
    from app.main import app

    db.configure(f"sqlite:///{tmp_path / 'u.db'}")
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def book(tmp_path):
    return write_workbook(tmp_path / "b.xlsx").read_bytes()


def preview(c, name, data, ctype=XLSX_TYPE):
    return c.post("/api/import/preview", files={"file": (name, data, ctype)})


@pytest.mark.parametrize("ctype", [XLSX_TYPE, "application/octet-stream", "", "application/zip"])
def test_content_type_is_not_trusted(api, book, ctype):
    r = preview(api, "book.xlsx", book, ctype)
    assert r.status_code == 200 and r.json()["report"]["ok"]


@pytest.mark.parametrize("name", ["cumulative_portfolio_2026.xlsx", "My Portfolio (1).XLSX", "Portföy ₹ 2026.xlsx",
                                  "C:\\fakepath\\book.xlsx", "book"])
def test_odd_file_names(api, book, name):
    r = preview(api, name, book)
    assert r.status_code == 200, r.text
    assert r.json()["file_name"].lower().endswith(".xlsx") and "\\" not in r.json()["file_name"]


def test_very_long_file_name_is_shortened_not_a_500(api, book):
    r = preview(api, "x" * 400 + ".xlsx", book)
    assert r.status_code == 200, r.text
    name = r.json()["file_name"]
    assert len(name) <= 300 and name.endswith(".xlsx")
    c = api.post("/api/import/confirm", json={"token": r.json()["token"]})
    assert c.status_code == 200 and c.json()["report"]["ok"]


def test_old_xls_and_other_extensions_are_refused_with_a_reason(api, book):
    r = preview(api, "book.xls", book)
    assert r.status_code == 400 and ".xls" in r.json()["detail"] and r.json()["request_id"]
    r = preview(api, "book.csv", b"a,b\n")
    assert r.status_code == 400 and ".xlsx" in r.json()["detail"]


def test_content_that_is_not_an_xlsx_is_refused_before_parsing(api):
    r = preview(api, "book.xlsx", b"<html>Sign in to your drive</html>" * 10)
    assert r.status_code == 400
    assert "not an Excel .xlsx" in r.json()["detail"] and r.json()["request_id"]


def test_empty_file(api):
    r = preview(api, "book.xlsx", b"")
    assert r.status_code == 400 and "empty" in r.json()["detail"]


def test_over_10_mb_is_413_with_the_size(api, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "max_request_bytes", 10**9)  # the per-file check, not the request limit
    big = b"PK\x03\x04" + b"0" * (10 * 1024 * 1024 + 10)
    r = preview(api, "book.xlsx", big)
    assert r.status_code == 413 and "10 MB" in r.json()["detail"] and r.json()["request_id"]


def test_over_10_mb_request_is_refused_by_the_middleware_too(api):
    r = preview(api, "book.xlsx", b"PK\x03\x04" + b"0" * (10 * 1024 * 1024 + 10))
    assert r.status_code == 413 and "too large" in r.json()["detail"].lower()


def test_unit_check_upload():
    from app.importer.upload import UploadRejected, check_upload

    assert check_upload("a b.xlsx", b"PK\x03\x04rest", 100) == "a b.xlsx"
    assert check_upload(None, b"PK\x03\x04", 100) == "workbook.xlsx"
    with pytest.raises(UploadRejected) as e:
        check_upload("a.xlsx", b"PK\x03\x04" + b"0" * 200, 100)
    assert e.value.status == 413
