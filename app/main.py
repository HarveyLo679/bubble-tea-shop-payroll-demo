# -*- coding: utf-8 -*-
"""示範茶飲人事薪資系統 — 單機版。

啟動：./啟動系統.command  或  .venv/bin/python -m app.main
"""
from __future__ import annotations

import datetime as dt
import webbrowser
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .db import init_db, session_secret

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


# ── 模板過濾器 ────────────────────────────────────────────────────

def money(v) -> str:
    """1234.0 → '1,234'；0 → '-'；負數 → '-1,234'"""
    if v is None or v == "":
        return "-"
    d = Decimal(str(v)).quantize(Decimal("1"))
    if d == 0:
        return "-"
    return f"{d:,}"


def money0(v) -> str:
    """同 money，但 0 顯示為 0。"""
    if v is None or v == "":
        return "0"
    return f"{Decimal(str(v)).quantize(Decimal('1')):,}"


def hours(v) -> str:
    if not v:
        return "-"
    return f"{float(v):g}"


def pct(v) -> str:
    if v is None:
        return "-"
    return f"{float(v) * 100:g}%"


def ymd(v) -> str:
    if not v:
        return ""
    if isinstance(v, (dt.date, dt.datetime)):
        return v.strftime("%Y-%m-%d")
    return str(v)


def md(v) -> str:
    if not v:
        return ""
    return v.strftime("%m/%d") if isinstance(v, (dt.date, dt.datetime)) else str(v)


def hm(v) -> str:
    if not v:
        return ""
    return v.strftime("%H:%M") if isinstance(v, dt.time) else str(v)


def roc(v) -> str:
    """西元 → 民國，例：2026-07-05 → 115/07/05"""
    if not v:
        return ""
    return f"{v.year - 1911}/{v.month:02d}/{v.day:02d}"


def asset_version() -> str:
    """靜態檔的版本字串，掛在 /static/… 後面當 ?v=。

    主管是自己更新程式的，而瀏覽器對沒有 Cache-Control 的 CSS／JS
    會自己決定要不要重抓 —— 結果是程式明明改好了，畫面卻還是舊的
    （凍結姓名欄那次就是這樣，白花了一輪來回確認）。
    網址帶上檔案的最後修改時間，檔案一改網址就變，瀏覽器一定會重新抓，
    也不必叫主管去清快取或按 Ctrl+F5。
    """
    latest = 0.0
    for f in (BASE_DIR / "static").glob("*"):
        if f.is_file():
            latest = max(latest, f.stat().st_mtime)
    return str(int(latest))


for fn in (money, money0, hours, pct, ymd, md, hm, roc):
    templates.env.filters[fn.__name__] = fn
templates.env.globals["today"] = dt.date.today
templates.env.globals["asset_version"] = asset_version


# ── 應用程式 ──────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    _apply_data_updates()
    yield


def _apply_data_updates() -> None:
    """改版時要補進既有資料庫的「資料」（不是結構）。

    init_db 只補欄位；像獎金級距改版這種是新增資料列，而 seed 只在第一次
    安裝時跑過，所以主管更新程式之後永遠拿不到新規則 —— 而且不會有任何
    提示，他會以為已經生效了。放在這裡每次啟動檢查一次，已經有就跳過。
    """
    from .db import SessionLocal
    from .seed import seed_bonus_revisions
    try:
        with SessionLocal() as db:
            added = seed_bonus_revisions(db)
            if added:
                db.commit()
                print(f"  獎金規則改版：新增 {added} 筆級距")
    except Exception as exc:                  # 補資料失敗不該擋住系統啟動
        print(f"  （獎金規則改版檢查略過：{exc}）")


app = FastAPI(title="示範茶飲人事薪資系統", docs_url=None, redoc_url=None,
              lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=session_secret(), max_age=86400)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


from .routers import core, month, payroll, people   # noqa: E402

app.include_router(core.router)
app.include_router(people.router)
app.include_router(month.router)
app.include_router(payroll.router)


@app.exception_handler(404)
async def not_found(request: Request, exc):
    return templates.TemplateResponse(
        request=request, name="error.html",
        context={"code": 404, "message": "找不到這個頁面"}, status_code=404)


def _port_in_use(host: str, port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def serve(host: str = "127.0.0.1", port: int = 8760, open_browser: bool = True):
    import uvicorn

    # 重複雙擊啟動檔時，直接把瀏覽器導到已經開著的那一個，
    # 而不是丟出一句英文的 address already in use。
    if _port_in_use(host, port):
        print("\n  系統已經在執行中了，不需要重開。")
        print(f"  正在幫你打開瀏覽器：http://{host}:{port}")
        print("  （如果要重新啟動，請先關掉另一個系統視窗）\n")
        if open_browser:
            webbrowser.open(f"http://{host}:{port}")
        try:
            input("  按 Enter 關閉這個視窗…")
        except (EOFError, KeyboardInterrupt):
            pass
        return

    if open_browser:
        import threading
        threading.Timer(1.2, lambda: webbrowser.open(f"http://{host}:{port}")).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    serve()
