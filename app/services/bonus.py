# -*- coding: utf-8 -*-
"""店長獎金 / 達標獎金 / 零差評獎金。

對應原本『店長.達標.零差評獎金』工作表。原表用 8 層巢狀 IF 比對營業額，
這裡改成級距表查詢，改規則只要改資料、不用改公式。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (AttendanceDay, BonusRule, BonusSetting, Employee, PayPeriod)
from .insurance import covered_days, r0


@dataclass
class BonusLine:
    employee_id: int
    name: str
    employment_type: str
    title: str | None
    worked_days: int = 0
    normal_hours: float = 0.0     # 正常班時數（8 小時以內）
    ot_hours: float = 0.0         # 加班時數
    manager: Decimal = Decimal(0)
    target: Decimal = Decimal(0)
    zero_review: Decimal = Decimal(0)
    reasons: list[str] = field(default_factory=list)

    @property
    def paid_hours(self) -> float:
        """零差評的分配基數：實際到班時數（正常班 ＋ 加班）。"""
        return round(self.normal_hours + self.ot_hours, 2)

    @property
    def total(self) -> Decimal:
        return self.manager + self.target + self.zero_review


@dataclass
class BonusResult:
    revenue: Decimal = Decimal(0)
    bad_reviews: int = 0
    zero_review_pool: Decimal = Decimal(0)
    pool_fulltime: Decimal = Decimal(0)
    pool_parttime: Decimal = Decimal(0)
    pool_manager: Decimal = Decimal(0)
    lines: list[BonusLine] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _rule_for(session: Session, kind: str, revenue: Decimal, ym: int):
    """查營業額落在哪一級。ym 是期間的年月（202609），決定用哪一版級距。

    同一個 kind 可能有好幾版（規則改過），取「生效年月 ≦ 這個期間」裡
    最新的那一版 —— 所以 8 月重新試算查到的還是舊級距，不會被 9 月的
    新規則改掉。
    """
    latest = session.scalar(
        select(func.max(BonusRule.effective_ym))
        .where(BonusRule.kind == kind, BonusRule.effective_ym <= ym))
    if latest is None:
        return None
    return session.scalars(
        select(BonusRule)
        .where(BonusRule.kind == kind,
               BonusRule.effective_ym == latest,
               BonusRule.min_revenue <= int(revenue),
               BonusRule.max_revenue >= int(revenue))
        .limit(1)).first()


def setting(session: Session, key: str, default: float) -> float:
    """給外面用的（薪資試算要讀幹部評分獎金的滿分金額）。"""
    return _setting(session, key, default)


def _setting(session: Session, key: str, default: float) -> float:
    row = session.scalars(select(BonusSetting)
                          .where(BonusSetting.key == key)).first()
    return row.value if row else default


def calculate(session: Session, period: PayPeriod,
              employees: list[Employee]) -> BonusResult:
    """計算當期三項獎金。

    店長獎金   營業額 × 級距% × 當月在職天數/30，限主管職稱為店長者
    達標獎金   依營業額級距的固定金額 ÷ 除數，發給正職且未於月中離職者
    零差評獎金 差評數 > 0 或營業額未達門檻 → 不發；否則
               獎金池 = 營業額 × 級距%
               正職佔 40% 均分、計時佔 60% 依上班時數比例、店長不參與
    """
    res = BonusResult(revenue=Decimal(period.revenue or 0),
                      bad_reviews=period.bad_reviews or 0)
    revenue = res.revenue
    ym = period.year * 100 + period.month      # 決定要用哪一版獎金級距

    split_ft = Decimal(str(_setting(session, "zero_review_fulltime", 0.4)))
    split_pt = Decimal(str(_setting(session, "zero_review_parttime", 0.6)))
    split_mgr = Decimal(str(_setting(session, "zero_review_manager", 0.0)))
    min_revenue = _setting(session, "zero_review_min_revenue", 1_000_000)

    # ---- 零差評獎金池 ----
    if res.bad_reviews > 0:
        res.notes.append(f"當月有 {res.bad_reviews} 則負評，零差評獎金不發放")
    elif revenue < min_revenue:
        res.notes.append(f"營業額未達 {int(min_revenue):,} 元，零差評獎金不發放")
    else:
        rule = _rule_for(session, "zero_review", revenue, ym)
        if rule and rule.pct:
            res.zero_review_pool = r0(revenue * Decimal(str(rule.pct)))
        else:
            res.notes.append("找不到對應的零差評獎金級距")
    res.pool_fulltime = r0(res.zero_review_pool * split_ft)
    res.pool_parttime = r0(res.zero_review_pool * split_pt)
    res.pool_manager = r0(res.zero_review_pool * split_mgr)

    # ---- 每人在職天數與時數 ----
    # 零差評按「實際到班時數」分，**含加班**（2026-09-23 使用者確認）。
    #
    # 以前只用 normal_hours，而 normal_hours 有兩個上限：每天超過 8 小時的
    # 部分歸到 ot_hours，休息日／例假日／國定假日出勤則整天都是 ot_hours。
    # 那些時間人確實在店裡，卻分不到零差評 —— 有加班的人被稀釋掉，
    # 沒加班的人反而多拿。
    hours_map: dict[int, tuple[float, float]] = {}
    rows = session.execute(
        select(AttendanceDay.employee_id, AttendanceDay.normal_hours,
               AttendanceDay.ot_hours)
        .where(AttendanceDay.period_id == period.id)).all()
    for emp_id, h, ot in rows:
        n, o = hours_map.get(emp_id, (0.0, 0.0))
        hours_map[emp_id] = (n + (h or 0), o + (ot or 0))

    last_day = _month_last_day(period.year, period.month)
    lines: list[BonusLine] = []
    for emp in employees:
        days = covered_days(period.year, period.month, emp.hired_on, emp.resigned_on)
        if days == 0:
            continue
        left_mid_month = bool(emp.resigned_on and emp.resigned_on.year == period.year
                              and emp.resigned_on.month == period.month
                              and emp.resigned_on < last_day)
        lines.append(BonusLine(
            employee_id=emp.id, name=emp.name, employment_type=emp.employment_type,
            title=emp.title, worked_days=days,
            normal_hours=round(hours_map.get(emp.id, (0.0, 0.0))[0], 2),
            ot_hours=round(hours_map.get(emp.id, (0.0, 0.0))[1], 2),
            reasons=["月中離職"] if left_mid_month else []))

    # ---- 店長獎金 ----
    mgr_rule = _rule_for(session, "manager", revenue, ym)
    for ln in lines:
        if ln.title == "店長" and mgr_rule and mgr_rule.pct:
            ln.manager = r0(revenue * Decimal(str(mgr_rule.pct))
                            * Decimal(ln.worked_days) / 30)

    # ---- 達標獎金 ----
    target_rule = _rule_for(session, "target", revenue, ym)
    divisor = max(1, period.target_divisor or 1)
    if target_rule and target_rule.amount:
        for ln in lines:
            if ln.employment_type == "正職" and ln.title != "店長" \
                    and "月中離職" not in ln.reasons:
                ln.target = r0(Decimal(target_rule.amount) / divisor)
    elif revenue:
        res.notes.append("營業額未達達標獎金門檻")

    # ---- 零差評獎金 ----
    eligible = [l for l in lines if l.title != "店長" and "月中離職" not in l.reasons]
    ft = [l for l in eligible if l.employment_type == "正職"]
    pt = [l for l in eligible if l.employment_type != "正職"]

    if ft and res.pool_fulltime:
        share = r0(res.pool_fulltime / len(ft))       # 正職均分
        for l in ft:
            l.zero_review = share
    total_hours = sum(Decimal(str(l.paid_hours)) for l in pt)
    if pt and res.pool_parttime and total_hours > 0:
        for l in pt:                                   # 計時依時數比例（含加班）
            l.zero_review = r0(res.pool_parttime * Decimal(str(l.paid_hours))
                               / total_hours)

    res.lines = lines
    return res


def _month_last_day(year: int, month: int) -> dt.date:
    if month == 12:
        return dt.date(year, 12, 31)
    return dt.date(year, month + 1, 1) - dt.timedelta(days=1)
