# -*- coding: utf-8 -*-
"""薪資清冊試算 — 把出勤、請假、獎金、保險彙整成每人一列。

對應原本『薪資清冊』的 46 個欄位。
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import (Adjustment, Employee, Mileage, PayPeriod, PayrollLine,
                      RateSet, SCORE_BONUS_FROM_YM, SHIFT_ALLOWANCE_FROM_YM,
                      SupervisorScore)
from . import attendance as att
from . import bonus as bonus_svc
from . import leave as leave_svc
from . import policy as policy_svc
from .insurance import (bracket_amount, calc_health, calc_labor, calc_pension,
                        covered_days, r0, wage_arrears_total)

# 手動加減項的種類
ADJUSTMENT_KINDS = [
    ("其他津貼", "加項，計入應稅薪資"),
    ("三節禮金", "加項，通常以現金發放"),
    ("免稅特休未休", "加項，特休未休折現（免稅）"),
    ("代扣所得稅", "減項，請填負數"),
    ("代扣補充保費", "減項，請填負數"),
    ("其他代扣", "減項，如制服費、帽子，請填負數"),
    ("已付現金", "減項，已先用現金給付的部分，請填負數"),
]


def ceil0(value) -> Decimal:
    return Decimal(value).quantize(Decimal("1"), rounding=ROUND_CEILING)


@dataclass
class RunResult:
    lines: int = 0
    warnings: list[str] = None
    wage_arrears: Decimal = Decimal(0)

    def __post_init__(self):
        if self.warnings is None:
            self.warnings = []


def _zero_init(line: PayrollLine) -> None:
    """把所有數值欄位先設成 0。

    SQLAlchemy 的 default= 只在 INSERT 當下才套用，物件剛建立時仍是 None，
    後面的加總會炸掉，所以在計算前先歸零。
    """
    for col in PayrollLine.__table__.columns:
        if col.name in ("id", "period_id", "employee_id"):
            continue
        if getattr(line, col.name, None) is not None:
            continue
        if isinstance(col.type, type(PayrollLine.__table__.c.base_pay.type)):
            setattr(line, col.name, Decimal(0))
        elif col.type.python_type in (int, float):
            setattr(line, col.name, col.type.python_type(0))


def eligible_employees(session: Session, period: PayPeriod) -> list[Employee]:
    """當月有在職（含月中到職、月中離職）的員工。"""
    out = []
    for emp in session.scalars(select(Employee).order_by(Employee.code)).all():
        if not emp.hired_on:
            continue
        if covered_days(period.year, period.month, emp.hired_on, emp.resigned_on) > 0:
            out.append(emp)
    return out


def run(session: Session, period: PayPeriod) -> RunResult:
    """重算整個期間的薪資清冊。期間鎖定後拒絕執行。"""
    if period.locked:
        raise ValueError(f"{period.label} 已鎖定，請先解除鎖定再重算")

    rates = session.get(RateSet, period.rate_set_id)
    if rates is None:
        raise ValueError("此期間尚未指定年度費率，請先到「級距與費率」設定")

    result = RunResult()
    policy_svc.ensure_defaults(session)
    late_grace = policy_svc.get_int(session, "late_grace_minutes", 30)
    late_kills_bonus = policy_svc.flag(session, "late_affects_attendance_bonus")
    employees = eligible_employees(session, period)

    bonus_result = bonus_svc.calculate(session, period, employees)
    bonus_by_emp = {b.employee_id: b for b in bonus_result.lines}

    mileage_by_emp = {m.employee_id: m for m in session.scalars(
        select(Mileage).where(Mileage.period_id == period.id)).all()}

    # 幹部評分獎金（2026-09 正職新制）。生效前的月份完全不碰，
    # 重新試算 8 月以前不會多出這一筆。
    ym = period.year * 100 + period.month
    score_ym_active = ym >= SCORE_BONUS_FROM_YM
    shift_ym_active = ym >= SHIFT_ALLOWANCE_FROM_YM
    # 2026-09 起，整月正職的加班津貼改按實際出勤比例發放。
    # 每月固定休 8 天；另外再扣掉「假日認定」中標成國定假日的天數。
    # 例如 9 月有 30 天、2 天國定假日，滿額時數就是 (30-8-2)*8=160。
    month_days = calendar.monthrange(period.year, period.month)[1]
    national_holidays = sum(
        1 for h in att.load_holidays(session, period.year, period.month).values()
        if h.day_type == "國定假日")
    overtime_allowance_target_hours = max(
        0, (month_days - 8 - national_holidays) * 8)
    scores = {s.employee_id: s for s in session.scalars(
        select(SupervisorScore)
        .where(SupervisorScore.period_id == period.id)).all()} \
        if score_ym_active else {}
    score_max = bonus_svc.setting(session, "score_bonus_max", 5000)

    adj_by_emp: dict[int, dict[str, Decimal]] = {}
    for a in session.scalars(select(Adjustment)
                             .where(Adjustment.period_id == period.id)).all():
        adj_by_emp.setdefault(a.employee_id, {})
        adj_by_emp[a.employee_id][a.kind] = \
            adj_by_emp[a.employee_id].get(a.kind, Decimal(0)) + Decimal(a.amount or 0)

    session.execute(delete(PayrollLine).where(PayrollLine.period_id == period.id))

    arrears_bases: list[Decimal] = []

    for emp in employees:
        line = PayrollLine(period_id=period.id, employee_id=emp.id,
                           employment_type=emp.employment_type, title=emp.title)
        _zero_init(line)

        # ── 在職 / 投保天數 ──────────────────────────────────
        line.worked_days = covered_days(period.year, period.month,
                                        emp.hired_on, emp.resigned_on)

        labor = calc_labor(session, rates, emp, period.year, period.month)
        health = calc_health(session, rates, emp, period.year, period.month)
        pension = calc_pension(session, rates, emp, period.year, period.month,
                               labor.days)
        line.insured_days = labor.days
        line.labor_salary = labor.insured_salary
        line.health_salary = health.insured_salary
        line.pension_salary = pension.pension_salary
        line.wage_arrears_base = labor.wage_arrears_base
        arrears_bases.append(labor.wage_arrears_base)

        # ── 出勤 / 請假 ─────────────────────────────────────
        leave_svc.recalc_records(session, period, emp)
        lv = leave_svc.summarize(session, period, emp)
        ma = att.summarize(session, period, emp, rates.tax_free_ot_hours)

        line.normal_hours = ma.normal_hours
        line.ot_tax_free = ma.ot_tax_free
        line.ot_tax_free_holiday = ma.ot_pay_holiday
        line.ot_taxable = ma.ot_taxable
        line.leave_deduction_keep = lv.deduction_keep
        line.leave_deduction_lose = lv.deduction_lose

        # ── 遲到 ───────────────────────────────────────────
        # 遲到**只**在這裡扣一次。當天的計薪時數不會因為遲到而減少
        # （見 attendance.resolve_times：計薪一律從班表開始起算），
        # 所以正職和計時的規則完全一樣：
        #
        #   每月累計遲到（上班遲到＋休息超過 30 分）≦ 門檻 → 完全不扣
        #                                          > 門檻 → 連門檻內的一起全額扣
        #
        # 門檻是「有沒有超過」的判斷線，不是每個月固定送的免罰額度。
        line.late_minutes = ma.late_minutes
        billable_late = ma.late_minutes if ma.late_minutes > late_grace else 0
        line.late_paid_minutes = billable_late
        line.late_deduction = (-r0(Decimal(billable_late)
                                   * emp.effective_hourly_at(period.year,
                                                             period.month) / 60)
                               if billable_late else Decimal(0))

        # ── 本薪 ────────────────────────────────────────────
        prorate = Decimal(line.worked_days) / 30
        if emp.is_fulltime:
            line.base_pay = ceil0(Decimal(emp.base_monthly or 0) * prorate)
        else:
            line.hourly_pay = ceil0(Decimal(emp.hourly_rate or 0)
                                    * Decimal(str(ma.normal_hours)))

        # 全勤津貼：需整月在職且沒有會扣全勤的請假
        full_month = line.worked_days >= 30
        # 遲到超過門檻**只扣全勤津貼**，加班津貼照發，而且只適用正職。
        # 計時人員的薪水本來就是照時數算，遲到那幾分鐘已經在上面扣過一次，
        # 再連津貼一起拿掉等於同一件事罰兩次。
        late_kills = (late_kills_bonus and billable_late > 0
                      and emp.is_fulltime)
        line.attendance_allowance = (
            Decimal(emp.attendance_allowance or 0)
            if full_month and not lv.loses_attendance_bonus and not late_kills
            else Decimal(0))
        # 加班津貼：
        # 未滿月依在職日數比例。2026-09 起，整月正職按正常班時數比例發放。
        # 扣全勤的假只影響全勤津貼，請假當天未出勤的時數自然不計入。
        if not full_month:
            line.overtime_allowance = ceil0(Decimal(emp.overtime_allowance or 0) * prorate)
        elif emp.is_fulltime and ym >= SCORE_BONUS_FROM_YM:
            full = Decimal(emp.overtime_allowance or 0)
            if overtime_allowance_target_hours > 0:
                hours = Decimal(str(ma.normal_hours))
                amount = full * hours / overtime_allowance_target_hours
                line.overtime_allowance = min(full, ceil0(amount))
            else:
                line.overtime_allowance = Decimal(0)
        else:
            line.overtime_allowance = Decimal(emp.overtime_allowance or 0)

        line.supervisor_allowance = (
            ceil0(Decimal(emp.supervisor_allowance or 0) * prorate) if not full_month
            else Decimal(emp.supervisor_allowance or 0))
        # 輪班津貼：固定給與，未滿月依比例（和主管加給同一種處理方式）。
        # 生效年月之前完全不發 —— 主管在 9 月把 1,000 填進員工資料，
        # 8 月重新試算不該跟著多一筆。
        shift = Decimal(emp.shift_allowance or 0) if shift_ym_active else Decimal(0)
        line.shift_allowance = (ceil0(shift * prorate) if not full_month
                                else shift)

        # 幹部評分獎金：滿分金額 × 總分%，只有正職有，未滿月依比例。
        # 沒有評分紀錄不是 0 分，是「還沒評」—— 出警告要主管去打分，
        # 不然他忘了打就變成無聲地少發一筆獎金。
        if emp.is_fulltime and score_ym_active:
            sc = scores.get(emp.id)
            if sc is None:
                result.warnings.append(f"{emp.code} 尚未填幹部評分，本月獎金以 0 計")
            else:
                amount = Decimal(score_max) * Decimal(sc.total) / 100
                line.score_bonus = ceil0(amount * prorate if not full_month
                                         else amount)

        # ── 獎金 / 津貼 ─────────────────────────────────────
        b = bonus_by_emp.get(emp.id)
        if b:
            line.manager_bonus = b.manager
            line.target_bonus = b.target
            line.zero_review_bonus = b.zero_review

        mi = mileage_by_emp.get(emp.id)
        line.mileage = Decimal(mi.amount or 0) if mi else Decimal(0)

        adj = adj_by_emp.get(emp.id, {})
        line.other_allowance = ma.ot_taxable + adj.get("其他津貼", Decimal(0)) \
            + adj.get("三節禮金", Decimal(0))
        line.annual_leave_cash = adj.get("免稅特休未休", Decimal(0))
        line.tax_withheld = adj.get("代扣所得稅", Decimal(0))
        line.supplement_fee = adj.get("代扣補充保費", Decimal(0))
        line.other_deduction = adj.get("其他代扣", Decimal(0))
        line.cash_paid = adj.get("已付現金", Decimal(0))

        # ── 給付合計 ───────────────────────────────────────
        gross = (line.base_pay + line.hourly_pay + line.attendance_allowance
                 + line.overtime_allowance + line.supervisor_allowance
                 + line.shift_allowance + line.score_bonus
                 + line.manager_bonus + line.target_bonus + line.zero_review_bonus
                 + line.mileage + line.other_allowance
                 + line.leave_deduction_keep + line.leave_deduction_lose
                 + line.late_deduction
                 + line.ot_tax_free + line.ot_tax_free_holiday
                 + line.annual_leave_cash)
        if emp.is_fulltime:
            line.gross_fulltime = gross
        else:
            line.gross_parttime = gross

        # ── 代扣 ───────────────────────────────────────────
        # 上面兩筆已經是扣掉身心障礙補助後的實扣金額（見 insurance.py），
        # 補助額另外留一份紀錄，方便和勞保局／健保署的繳款單對帳
        line.labor_fee = -labor.employee_fee
        line.health_fee = -health.employee_fee
        line.disability_subsidy = labor.subsidy + health.subsidy
        line.pension_self = -pension.employee_fee

        line.transfer_amount = max(Decimal(0), gross + line.tax_withheld
                                   + line.labor_fee + line.health_fee
                                   + line.supplement_fee + line.pension_self
                                   + line.other_deduction + line.cash_paid)

        # ── 申報 ───────────────────────────────────────────
        # 應稅薪資 = 給付總額 - 免稅加班費 - 免稅特休未休 - 勞退自提
        line.taxable_salary = (gross - line.ot_tax_free - line.ot_tax_free_holiday
                               - line.annual_leave_cash + line.pension_self)
        line.supplement_base = Decimal(health.supplement_base)
        # 二代健保：當月薪資超過投保金額的部分，按 2.11% 計收
        diff = line.taxable_salary - line.supplement_base
        line.supplement_estimate = (r0(diff * Decimal(str(rates.supplement_rate)))
                                    if diff > 0 and health.supplement_base else Decimal(0))

        # ── 公司負擔 ───────────────────────────────────────
        line.employer_labor = labor.employer_fee
        line.employer_occupational = labor.occupational_fee
        line.employer_health = health.employer_fee
        line.employer_pension = pension.employer_fee

        notes = []
        if labor.note:
            notes.append(labor.note)
        if pension.note:
            notes.append(pension.note)
        if health.mid_month_resign:
            notes.append("健保當月中途轉出，免收")
        if b and b.reasons:
            notes.extend(b.reasons)
        line.note = "；".join(notes) or None

        # 「一律最低級距」若讓投保薪資低於約定薪資，就是高薪低報，要提醒
        if emp.use_minimum_bracket and not emp.labor_salary_override:
            by_wage = bracket_amount(session, rates.id, "labor",
                                     emp.agreed_salary_at(period.year,
                                                          period.month))
            if by_wage > line.labor_salary:
                result.warnings.append(
                    f"{emp.name}（{emp.code}）設為「一律最低級距」，勞保投保 "
                    f"{line.labor_salary:,} 低於約定薪資對應的 {by_wage:,}，"
                    f"屬高薪低報，請確認")

        if line.transfer_amount == 0 and gross > 0:
            result.warnings.append(f"{emp.name}（{emp.code}）代扣金額大於給付，轉帳為 0，請確認")

        session.add(line)
        result.lines += 1

    result.wage_arrears = wage_arrears_total(rates, arrears_bases)
    result.warnings.extend(bonus_result.notes)
    session.flush()
    return result


def lines_for(session: Session, period: PayPeriod) -> list[tuple[PayrollLine, Employee]]:
    rows = session.execute(
        select(PayrollLine, Employee)
        .join(Employee, Employee.id == PayrollLine.employee_id)
        .where(PayrollLine.period_id == period.id)
        .order_by(Employee.code)).all()
    return [(l, e) for l, e in rows]


def stale_check(session: Session, period: PayPeriod) -> dict[int, list[str]]:
    """找出「員工資料改過、但清冊還沒重新試算」的列。

    清冊是**當下的快照** —— 這樣已經發過的薪資才不會因為後來改了員工設定
    就悄悄變動。但主管改完員工資料回來看清冊，看到的是舊數字，
    就會覺得兩邊不同步。所以這裡主動比對並在畫面上講出來。

    回傳 {payroll_line.id: ["勞保投保薪資 20,008 → 11,100", …]}
    """
    if period.rate_set_id is None:
        return {}
    rates = session.get(RateSet, period.rate_set_id)
    if rates is None:
        return {}

    out: dict[int, list[str]] = {}
    for line, emp in lines_for(session, period):
        labor = calc_labor(session, rates, emp, period.year, period.month)
        health = calc_health(session, rates, emp, period.year, period.month)
        pension = calc_pension(session, rates, emp, period.year, period.month,
                               labor.days)
        checks = [
            ("勞保投保薪資", int(line.labor_salary or 0), labor.insured_salary),
            ("健保投保金額", int(line.health_salary or 0), health.insured_salary),
            ("勞退提繳工資", int(line.pension_salary or 0), pension.pension_salary),
            ("勞保投保天數", int(line.insured_days or 0), labor.days),
            # 身障補助常常是次月接到繳費通知才知道，主管補勾之後要提醒重算
            ("身心障礙補助", int(line.disability_subsidy or 0),
             int(labor.subsidy + health.subsidy)),
        ]
        diffs = [f"{name} {was:,} → {now:,}" for name, was, now in checks if was != now]
        if diffs:
            out[line.id] = diffs
    return out


def totals(lines) -> dict:
    """清冊底部合計列。"""
    keys = ["base_pay", "hourly_pay", "attendance_allowance", "overtime_allowance",
            "supervisor_allowance", "shift_allowance", "score_bonus",
            "manager_bonus", "target_bonus",
            "zero_review_bonus", "mileage", "other_allowance",
            "leave_deduction_keep", "leave_deduction_lose", "late_deduction",
            "late_minutes", "late_paid_minutes", "ot_tax_free",
            "ot_tax_free_holiday", "annual_leave_cash", "gross_fulltime",
            "gross_parttime", "tax_withheld", "labor_fee", "health_fee",
            "supplement_fee", "disability_subsidy",
            "pension_self", "other_deduction", "cash_paid",
            "transfer_amount", "taxable_salary", "supplement_estimate",
            "employer_labor", "employer_occupational",
            "employer_health", "employer_pension"]
    out = {k: Decimal(0) for k in keys}
    for line, _emp in lines:
        for k in keys:
            out[k] += Decimal(getattr(line, k) or 0)
    return out
