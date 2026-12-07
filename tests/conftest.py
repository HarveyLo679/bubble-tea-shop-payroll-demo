# -*- coding: utf-8 -*-
"""測試一律跑在暫存資料庫，絕不碰到 data/erp.db 的正式資料。

這個檔案會在任何 app.* 被 import 之前先設好 PAYROLL_DATA_DIR，
所以匯入順序不影響結果。
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="payroll-demo-test-"))
os.environ["PAYROLL_DATA_DIR"] = str(_TMP)

from app import seed          # noqa: E402
from app.db import init_db    # noqa: E402

init_db()
seed.main(with_employees=False)


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TMP, ignore_errors=True)
