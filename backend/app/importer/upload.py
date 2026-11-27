"""Checks on an uploaded workbook before it is parsed.

The bytes decide, not the browser: Android browsers and cloud pickers often send application/octet-stream or an
empty content type, and some drop the file extension. An .xlsx file is a zip archive, so it must start with the
zip signature. Every refusal carries a reason a person can act on; none of them echo file content."""

from __future__ import annotations

from pathlib import PurePosixPath

ZIP_SIGNATURE = b"PK\x03\x04"
MAX_NAME_CHARS = 300  # import_runs.file_name / import_previews.file_name are VARCHAR(300)


class UploadRejected(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def safe_name(filename: str | None) -> str:
    """Base name only (browsers may send C:\\fakepath\\...), with an .xlsx extension, at most 300 characters."""
    name = PurePosixPath((filename or "").replace("\\", "/")).name.strip()
    stem = name[:-5] if name.lower().endswith(".xlsx") else name
    stem = stem.strip() or "workbook"
    return stem[: MAX_NAME_CHARS - 5] + (name[-5:] if name.lower().endswith(".xlsx") else ".xlsx")


def check_upload(filename: str | None, data: bytes, max_bytes: int) -> str:
    """Returns the name to store; raises UploadRejected (400/413) with the reason."""
    name = PurePosixPath((filename or "").replace("\\", "/")).name.strip()
    suffix = PurePosixPath(name).suffix.lower()
    if suffix == ".xls":
        raise UploadRejected(400, "This is an old-format .xls file. Open it in Excel or Google Sheets, save or "
                                  "download it as .xlsx, and upload that file.")
    if suffix and suffix != ".xlsx":
        raise UploadRejected(400, "Please upload an .xlsx workbook (the chosen file is not .xlsx).")
    if len(data) > max_bytes:
        raise UploadRejected(413, f"File too large: {len(data) / (1024 * 1024):.1f} MB "
                                  f"(limit {max_bytes // (1024 * 1024) or max_bytes} {'MB' if max_bytes >= 1024 * 1024 else 'bytes'}).")
    if not data:
        raise UploadRejected(400, "The file is empty (0 bytes). If you picked it from a cloud drive, download it "
                                  "to the device first, then upload it.")
    if not data.startswith(ZIP_SIGNATURE):
        raise UploadRejected(400, "This file is not an Excel .xlsx workbook (its content is not the zip-based "
                                  "Excel format). From Google Sheets or Numbers, export or download it as "
                                  "Microsoft Excel (.xlsx).")
    return safe_name(name)
