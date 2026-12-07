# -*- coding: utf-8 -*-
"""公司政策參數。與法定費率分開 —— 這些是店裡自己訂的規則。"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Policy

# key, 預設值, 顯示名稱, 說明
DEFAULTS: list[tuple[str, float, str, str]] = [
    ("shift_round_minutes", 15, "班別取整分鐘",
     "一般人員的計薪單位，預設 15 分鐘（整點、15、30、45 分）。沒有排班資料時，"
     "把上班打卡取整到最近的一格（9:40 → 9:45 的班）；下班一律無條件捨去"
     "（13:20 → 13:15）。勾選「每分鐘計薪」的人員不受這個設定影響。"),
    ("late_grace_minutes", 30, "每月遲到門檻分鐘",
     "一個月累積遲到（上班遲到＋休息超過 30 分鐘）在這個分鐘數以內完全不扣薪；"
     "一旦超過，就連門檻內的那 30 分鐘一起扣。這是「有沒有超過」的判斷線，"
     "不是每個月固定送的免罰額度。"),
    ("no_break_start_hour", 15, "幾點後上班不扣休息",
     "一般人員在這個時間（含）之後才開始上班的，整段都不扣休息時間 —— "
     "下午到晚上沒有尖峰，人員在店裡隨時可以喘口氣，不會有固定的休息時段把人換下來。"
     "勾選「每分鐘計薪」的人員不受這個設定影響。"),
    ("late_affects_attendance_bonus", 1, "遲到影響全勤津貼（僅正職）",
     "0＝否，1＝是。設為 1 時，當月遲到累計超過上面的門檻，**全勤津貼不發**。"
     "加班津貼照發 —— 遲到只影響全勤獎金這一項。"
     "只對正職有效 —— 計時人員的薪水本來就照時數算，遲到那幾分鐘已經扣過一次，"
     "再拿掉津貼等於同一件事罰兩次。"),
    ("mileage_per_km", 2, "里程津貼每公里", "里程津貼的預設單價。"),
]


# 每個設定的合法範圍（含頭尾）。設定頁是自由輸入的數字欄位，沒有範圍時
# 只要填 0 就會出事 —— 「班別取整分鐘」是除數，填 0 會讓出勤相關的每一頁
# 都當掉（除以零），而且存檔當下完全看不出來，要等下次打開出勤表才發現。
LIMITS: dict[str, tuple[float, float]] = {
    "shift_round_minutes": (1, 60),
    "late_grace_minutes": (0, 480),
    "no_break_start_hour": (0, 23),
    "late_affects_attendance_bonus": (0, 1),
    "mileage_per_km": (0, 1000),
}


def _num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else str(v)


def range_problem(key: str, value: float) -> str | None:
    """超出範圍就回傳一句給主管看的話；沒問題回 None。"""
    limit = LIMITS.get(key)
    if limit is None or limit[0] <= value <= limit[1]:
        return None
    label = next((d[2] for d in DEFAULTS if d[0] == key), key)
    return (f"「{label}」要介於 {_num(limit[0])} 到 {_num(limit[1])} 之間，"
            f"填的 {_num(value)} 沒有存進去")


# 已經取消的參數，升級時一併清掉，免得留在設定頁上讓人以為還有作用。
#
# break_unit_minutes（每次休息 30 分）與 break_split_minutes（空檔超過 60 分
# 算兩頭班）從來沒有被計算讀過 —— 畫面讓人填、存檔還回「已更新」，實際算的
# 是 attendance.py 裡寫死的常數。這兩條是主管拍板的規則，本來就不該在設定頁
# 上被改，所以是把格子拿掉，不是把它接上去。常數維持 30／60 不變。
OBSOLETE = ("late_deduct_hourly", "break_unit_minutes", "break_split_minutes")

# 規則改版時要順便把「既有資料庫裡的舊值」帶過來的設定。
#
# ensure_defaults 只補「缺少的」項目，既有的值一律不動（主管自己調過的
# 不能被程式蓋掉）。但像「半小時制改成 15 分鐘制」這種是規則本身變了，
# 不帶過去的話主管更新完程式卻完全看不出差別。
#
# 只在「值還停在舊的預設」時才改，而且靠 _MIGRATION_KEY 記錄做到哪一號，
# 所以主管日後真的想調回 30 也不會被下次啟動again 改掉。
_MIGRATION_KEY = "_applied_migrations"      # 不顯示在設定頁
MIGRATIONS: tuple[tuple[int, str, float, float], ...] = (
    # (編號, 設定項, 舊值, 新值)
    (1, "shift_round_minutes", 30, 15),     # 2026-08-21 半小時制 → 15 分鐘制
    # 2026-09-08 主管確認：正職當月遲到超過門檻，全勤與加班津貼一起不發
    (2, "late_affects_attendance_bonus", 0, 1),
)


def ensure_defaults(session: Session) -> None:
    rows = {p.key: p for p in session.scalars(select(Policy)).all()}
    for key, value, label, note in DEFAULTS:
        if key not in rows:
            session.add(Policy(key=key, value=value, label=label, note=note))
            continue
        # 名稱和說明是我們寫的文案，不是主管填的資料 —— 規則改版之後要跟著更新，
        # 不然設定頁會一直停在舊的說明（值才是主管的，絕對不動）。
        rows[key].label, rows[key].note = label, note
    # 遲到現在一律只由每月門檻扣一次，正職與計時規則相同，
    # 不再需要「計時人員是否另外扣遲到」這個開關。
    for key in OBSOLETE:
        if key in rows:
            session.delete(rows[key])
    _apply_migrations(session, rows)
    session.flush()


def _apply_migrations(session: Session, rows: dict) -> None:
    """把規則改版時的舊預設值帶到新值，每一號只做一次。"""
    if not MIGRATIONS:
        return
    marker = rows.get(_MIGRATION_KEY)
    done = int(marker.value) if marker else 0
    latest = max(num for num, *_ in MIGRATIONS)
    if done >= latest:
        return
    for num, key, old_value, new_value in MIGRATIONS:
        if num <= done:
            continue
        row = rows.get(key)
        if row is not None and row.value == old_value:
            row.value = new_value
    if marker is None:
        session.add(Policy(key=_MIGRATION_KEY, value=latest,
                           label="（系統用）已套用的設定改版編號",
                           note="不要手動修改。記錄規則改版時的舊值帶新值做到第幾號。"))
    else:
        marker.value = latest


def get(session: Session, key: str, default: float = 0) -> float:
    row = session.scalars(select(Policy).where(Policy.key == key)).first()
    if row is not None:
        return row.value
    for k, v, _l, _n in DEFAULTS:
        if k == key:
            return v
    return default


def get_int(session: Session, key: str, default: int = 0) -> int:
    return int(get(session, key, default))


def flag(session: Session, key: str) -> bool:
    return get(session, key, 0) >= 1
