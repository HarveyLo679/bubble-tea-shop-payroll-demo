# -*- coding: utf-8 -*-
"""資料庫連線。單機版，資料就存在專案目錄下的 data/erp.db。"""
from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from .models import Base

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("PAYROLL_DATA_DIR", BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "erp.db"

engine = create_engine(f"sqlite:///{DB_PATH}", echo=False,
                       connect_args={"check_same_thread": False})


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_conn, _rec):
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA journal_mode=WAL")   # 斷電時比較不會壞檔
    cur.close()


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    Base.metadata.create_all(engine)
    _add_missing_columns()


def _add_missing_columns() -> None:
    """把新版程式多出來的欄位補進既有資料表。

    這個系統是單機安裝、由主管自己更新程式的，不可能叫他去跑 migration
    指令，所以改版時自動比對「模型有、資料庫沒有」的欄位並 ADD COLUMN。
    SQLite 的 ADD COLUMN 不會動到既有資料，安全。

    動手改結構之前一定先備份一份 —— 更新程式是最容易出事的時刻，
    萬一有狀況，data/backups/ 裡就有升級前的完整快照可以還原。

    只處理「新增欄位」；如果哪天要改欄位型別或刪欄位，就得另外寫搬移程式。
    """
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())

    # 先盤點缺哪些欄位，確定真的要改結構才備份
    pending: list[tuple[str, str]] = []
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        have = {c["name"] for c in inspector.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" ' \
                  f'{col.type.compile(engine.dialect)}'
            default = col.default.arg if col.default is not None else None
            if default is not None and not callable(default):
                literal = f"'{default}'" if isinstance(default, str) else default
                ddl += f" DEFAULT {literal}"
            pending.append((f"{table.name}.{col.name}", ddl))

    if not pending:
        return

    if DB_PATH.exists() and DB_PATH.stat().st_size > 0:
        try:
            path = backup(tag="升級前")
            print(f"  偵測到程式已更新，升級前已自動備份：{path.name}")
        except Exception as exc:                       # 備份失敗就不要動結構
            raise RuntimeError(
                f"升級前自動備份失敗（{exc}），為保護資料已停止。"
                f"請先手動複製 data/erp.db 再重試。") from exc

    with engine.begin() as conn:
        for name, ddl in pending:
            conn.execute(text(ddl))
    print(f"  資料庫已更新，新增 {len(pending)} 個欄位："
          f"{'、'.join(n for n, _ in pending[:6])}"
          f"{' …' if len(pending) > 6 else ''}")


def get_session() -> Session:
    """FastAPI dependency。"""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def session_secret() -> str:
    """瀏覽器 session 用的簽章金鑰。

    第一次啟動時隨機產生並存在 data/ 底下，不寫進程式碼，
    這樣公開原始碼也不會連帶洩漏金鑰。
    """
    key_file = DATA_DIR / "session.key"
    if key_file.exists():
        return key_file.read_text(encoding="utf-8").strip()
    import secrets
    key = secrets.token_urlsafe(48)
    key_file.write_text(key, encoding="utf-8")
    try:
        os.chmod(key_file, 0o600)
    except OSError:
        pass          # Windows 沒有 POSIX 權限，忽略即可
    return key


def backup(dest_dir: Path | None = None, tag: str = "") -> Path:
    """備份整個資料庫（含 WAL）到 backups/erp-YYYYMMDD-HHMMSS.db。

    用 sqlite3 的 backup API 而不是複製檔案，這樣 -wal 裡還沒寫回主檔的
    異動也會一起帶到備份裡。
    """
    import datetime as dt
    import sqlite3

    dest_dir = dest_dir or (DATA_DIR / "backups")
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = f"-{tag}" if tag else ""
    target = dest_dir / f"erp-{stamp}{suffix}.db"

    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    return target
