# -*- coding: utf-8 -*-
"""請假扣薪與特別休假。

修正原 Excel『請假統計表』R/S 欄的錯誤：判斷半薪時參照到上一列（D2）
導致條件永遠不成立，半薪假被當成全薪、完全沒扣到錢。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AnnualLeave, Employee, LeaveRecord, PayPeriod
from .insurance import r0

# 勞基法 §38 特別休假日數
ANNUAL_LEAVE_TABLE: list[tuple[float, int, str]] = [
    (0.5, 3, "滿6個月"),
    (1, 7, "滿1年"),
    (2, 10, "滿2年"),
    (3, 14, "滿3年"),
    (5, 15, "滿5年"),
    (10, 16, "滿10年"),
    (11, 17, "滿11年"),
    (12, 18, "滿12年"),
    (13, 19, "滿13年"),
    (14, 20, "滿14年"),
    (15, 21, "滿15年"),
    (16, 22, "滿16年"),
    (17, 23, "滿17年"),
    (18, 24, "滿18年"),
    (19, 25, "滿19年"),
    (20, 26, "滿20年"),
    (21, 27, "滿21年"),
    (22, 28, "滿22年"),
    (23, 29, "滿23年"),
    (24, 30, "滿24年"),
]


def annual_leave_days(years: float) -> tuple[int, str]:
    """依年資回傳（特休天數, 年資級距說明）。25 年以上每年加 1 天，上限 30 天。"""
    days, label = 0, "未滿6個月"
    for min_years, d, lbl in ANNUAL_LEAVE_TABLE:
        if years + 1e-9 >= min_years:
            days, label = d, lbl
    if years >= 25:
        days = min(30, 30)
        label = "滿25年以上"
    return days, label


def minutes_of(start: dt.time | None, end: dt.time | None,
               break_minutes: int = 0, full_day: bool = False,
               day_hours: float = 8) -> int:
    """請假分鐘數。整天假直接用約定日工時。"""
    if full_day:
        return int(round(day_hours * 60))
    if not start or not end:
        return 0
    s = start.hour * 60 + start.minute
    e = end.hour * 60 + end.minute
    if e < s:
        e += 24 * 60
    return max(0, e - s - abs(break_minutes or 0))


@dataclass
class LeaveSummary:
    minutes_keep: int = 0          # 不影響全勤的假別
    minutes_lose: int = 0          # 會扣全勤的假別
    deduction_keep: Decimal = Decimal(0)   # 負數
    deduction_lose: Decimal = Decimal(0)   # 負數
    loses_attendance_bonus: bool = False

    @property
    def total_deduction(self) -> Decimal:
        return self.deduction_keep + self.deduction_lose


def calc_deduction(record: LeaveRecord, hourly: Decimal) -> Decimal:
    """單筆請假扣薪（負數）。

    扣薪 = -(請假分鐘 × 分薪 × (1 - 給薪比例))
      全薪(1.0) → 不扣；半薪(0.5) → 扣一半；無薪(0) → 全扣
    """
    per_minute = Decimal(hourly) / 60
    unpaid_ratio = Decimal(str(1 - (record.pay_ratio or 0)))
    if unpaid_ratio <= 0 or record.minutes <= 0:
        return Decimal(0)
    return -r0(Decimal(record.minutes) * per_minute * unpaid_ratio)


def recalc_records(session: Session, period: PayPeriod, emp: Employee) -> None:
    """重算某員工當期所有請假紀錄的扣薪金額。"""
    rows = session.scalars(select(LeaveRecord).where(
        LeaveRecord.period_id == period.id,
        LeaveRecord.employee_id == emp.id)).all()
    hourly = emp.effective_hourly_at(period.year, period.month)
    for r in rows:
        if not r.minutes:
            r.minutes = minutes_of(r.start_time, r.end_time, r.break_minutes,
                                   r.full_day, emp.hours_per_day or 8)
        r.deduction = calc_deduction(r, hourly)
    session.flush()


def summarize(session: Session, period: PayPeriod, emp: Employee) -> LeaveSummary:
    """彙總當月請假，區分「會不會扣全勤」兩類。"""
    rows = session.scalars(select(LeaveRecord).where(
        LeaveRecord.period_id == period.id,
        LeaveRecord.employee_id == emp.id)).all()

    s = LeaveSummary()
    for r in rows:
        if r.keeps_attendance_bonus:
            s.minutes_keep += r.minutes or 0
            s.deduction_keep += Decimal(r.deduction or 0)
        else:
            s.minutes_lose += r.minutes or 0
            s.deduction_lose += Decimal(r.deduction or 0)
            s.loses_attendance_bonus = True
    return s


# ═══════════════════════════════════════════════════════════════════
#  特休
# ═══════════════════════════════════════════════════════════════════

def seniority_years(hired_on: dt.date, on: dt.date) -> float:
    days = (on - hired_on).days
    return days / 365.25


def build_entitlements(emp: Employee, until: dt.date | None = None) -> list[dict]:
    """依到職日推算歷年特休區間與天數（勞基法 §38，以週年制計算）。

    第一段：到職滿 6 個月當日起算 1 年
    之後：每滿 1 年起算 1 年
    """
    until = until or dt.date.today()
    if not emp.hired_on:
        return []

    out = []
    # 滿 6 個月
    half = _add_months(emp.hired_on, 6)
    if half <= until:
        days, label = annual_leave_days(0.5)
        out.append({"period_start": half, "period_end": _add_months(half, 12) - dt.timedelta(days=1),
                    "days": days, "label": label})

    year = 1
    while True:
        start = _add_years(emp.hired_on, year)
        if start > until:
            break
        days, label = annual_leave_days(float(year))
        out.append({"period_start": start,
                    "period_end": _add_years(start, 1) - dt.timedelta(days=1),
                    "days": days, "label": label})
        year += 1
        if year > 40:
            break
    return out


def sync_entitlements(session: Session, emp: Employee,
                      until: dt.date | None = None) -> int:
    """把應有的特休區間補進資料庫（已存在的不動，保留已休時數）。"""
    existing = {(a.period_start, a.period_end) for a in session.scalars(
        select(AnnualLeave).where(AnnualLeave.employee_id == emp.id)).all()}
    added = 0
    for e in build_entitlements(emp, until):
        key = (e["period_start"], e["period_end"])
        if key in existing:
            continue
        hours = e["days"] * (emp.hours_per_day or 8 if not emp.is_fulltime else 8)
        session.add(AnnualLeave(
            employee_id=emp.id, period_start=e["period_start"],
            period_end=e["period_end"], seniority_label=e["label"],
            days=e["days"], hours=hours,
            settle_period=e["period_end"].strftime("%Y-%m")))
        added += 1
    session.flush()
    return added


def _add_months(d: dt.date, months: int) -> dt.date:
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    day = min(d.day, _days_in_month(y, m))
    return dt.date(y, m, day)


def _add_years(d: dt.date, years: int) -> dt.date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:      # 2/29
        return d.replace(year=d.year + years, day=28)


def _days_in_month(y: int, m: int) -> int:
    if m == 12:
        return 31
    return (dt.date(y, m + 1, 1) - dt.date(y, m, 1)).days
