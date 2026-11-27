"""Memory regression for Render Free (512 MB): the import path must not pull in pandas or yfinance, and a whole
preview + confirm in a fresh process stays far below the limit. Measured with the Docker image under
--memory 512m: about 100 MB idle and 170 MB peak with the start-up price refresh running at the same time."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

from tests.conftest import base_txn_rows, write_workbook

LIMIT_MB = 300  # Render Free has 512 MB; leave room for the scheduler, a price refresh and the background matching

SCRIPT = textwrap.dedent("""
    import json, sys

    def peak_mb():
        # VmHWM belongs to this process image; ru_maxrss would include the parent's peak (kept across execve)
        for line in open("/proc/self/status"):
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) // 1024
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    from fastapi.testclient import TestClient
    from app import db
    import app.api.routes as routes
    db.configure("sqlite:///" + sys.argv[2])
    routes._resolve_after_import = lambda uid, rid: None  # the background step is measured separately (network)
    from app.main import app
    data = open(sys.argv[1], "rb").read()
    with TestClient(app) as c:
        p = c.post("/api/import/preview", files={"file": ("b.xlsx", data, "application/octet-stream")})
        r = c.post("/api/import/confirm", json={"token": p.json()["token"]})
    print(json.dumps({"preview": p.status_code, "confirm": r.status_code,
                      "heavy": [m for m in ("pandas", "yfinance") if m in sys.modules],
                      "maxrss_mb": peak_mb()}))
""")


def test_import_stays_small_and_never_loads_pandas_or_yfinance(tmp_path):
    import json

    rows = base_txn_rows() * 50  # ~950 rows, far more than a personal workbook
    for i, r in enumerate(rows):
        r[12] = f"row {i}"  # distinct rows
    book = write_workbook(tmp_path / "big.xlsx", txn_rows=rows)
    env = {**os.environ, "ENV": "test", "DEV_AUTH": "1", "SCHEDULER_ENABLED": "false", "DATA_DIR": str(tmp_path),
           "RATE_LIMITS_ENABLED": "false", "ANTHROPIC_API_KEY": ""}
    out = subprocess.run([sys.executable, "-c", SCRIPT, str(book), str(tmp_path / "m.db")], env=env,
                         cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr[-2000:]
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert res["preview"] == 200 and res["confirm"] == 200
    assert res["heavy"] == [], f"the import path loaded {res['heavy']}"
    assert res["maxrss_mb"] < LIMIT_MB, res
