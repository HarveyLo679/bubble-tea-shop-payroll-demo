# -*- coding: utf-8 -*-
"""2026-09 正職新制：輪班津貼與幹部評分獎金。

  底薪 28,500 ＋ 輪班津貼 1,000 ＋ 全勤 1,500 ＋ 加班津貼 1,500 ＝ 固定 32,500
  幹部評分獎金 ＝ 5,000 × 五項總分 ÷ 100（浮動，不計入約定薪資）
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import (AttendanceDay, Employee, Holiday, LeaveRecord, LeaveType,
                        PayPeriod, PayrollLine, RateSet, SupervisorScore)
from app.services import payroll as payroll_svc


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


def _period(db, year, month):
    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=year, month=month, rate_set_id=rs.id)
    db.add(p)
    db.flush()
    return p


def _emp(db, code, fulltime=True, insured=False):
    kw = dict(code=code, name=f"新制{code}", hired_on=dt.date(2024, 1, 1),
              attendance_allowance=Decimal(1500),
              overtime_allowance=Decimal(1500),
              shift_allowance=Decimal(1000))
    if insured:
        kw.update(labor_insured=True, insured_on=dt.date(2024, 1, 1),
                  health_role="B.員工", health_insured_on=dt.date(2024, 1, 1))
    if fulltime:
        kw.update(employment_type="正職", base_monthly=Decimal(28500))
    else:
        kw.update(employment_type="計時", hourly_rate=Decimal(206),
                  hours_per_day=8, days_per_week=5)
    e = Employee(**kw)
    db.add(e)
    db.flush()
    return e


def _line(db, period, emp):
    payroll_svc.run(db, period)
    return db.scalars(select(PayrollLine).where(
        PayrollLine.period_id == period.id,
        PayrollLine.employee_id == emp.id)).first()


def _attendance(db, period, emp, hours, day=1, day_type="平日"):
    normal = min(hours, 8) if day_type in ("平日", "颱風假", "店休") else 0
    row = AttendanceDay(period_id=period.id, employee_id=emp.id,
                        work_date=dt.date(period.year, period.month, day),
                        day_type=day_type, actual_hours=hours,
                        normal_hours=normal, ot_hours=hours - normal)
    db.add(row)
    db.flush()
    return row


# ═══════════════════════════════════════════════════════════════════
#  輪班津貼
# ═══════════════════════════════════════════════════════════════════


def test_overtime_allowance_uses_normal_hours_from_september(db):
    """9 月 30 天、沒有國定假日：滿額時數 (30-8)*8=176。"""
    e = _emp(db, "N000A")
    p = _period(db, 2026, 9)
    for day in range(1, 12):
        _attendance(db, p, e, 8, day)
    assert _line(db, p, e).overtime_allowance == Decimal(750)


def test_national_holidays_reduce_the_target_hours(db):
    """9 月有兩天國定假日：分母改成 (30-8-2)*8=160。"""
    e = _emp(db, "N000B")
    p = _period(db, 2026, 9)
    db.add_all([
        Holiday(date=dt.date(2026, 9, 10), day_type="國定假日"),
        Holiday(date=dt.date(2026, 9, 20), day_type="國定假日"),
    ])
    for day in range(1, 11):
        _attendance(db, p, e, 8, day)
    assert _line(db, p, e).overtime_allowance == Decimal(750)


@pytest.mark.parametrize("day_type", ["平日", "國定假日"])
def test_overtime_allowance_excludes_overtime_and_uses_normal_hours(db, day_type):
    """正常班 130 小時，即使另有 7.5 小時加班或實際欄為 0，仍領 1,219。"""
    e = _emp(db, "N000I")
    p = _period(db, 2026, 9)
    db.add_all([Holiday(date=dt.date(2026, 9, day), day_type="國定假日")
                for day in (25, 28)])
    for day in range(1, 18):
        hours = 9.5 if day_type == "平日" and day <= 5 else (8 if day <= 16 else 2)
        row = _attendance(db, p, e, hours, day)
        row.actual_hours = 0
    if day_type == "國定假日":
        _attendance(db, p, e, 7.5, 25, day_type)

    assert _line(db, p, e).overtime_allowance == Decimal(1219)


def test_overtime_allowance_is_capped_at_the_full_amount(db):
    e = _emp(db, "N000C")
    p = _period(db, 2026, 9)
    for day in range(1, 26):
        _attendance(db, p, e, 8, day)
    assert _line(db, p, e).overtime_allowance == Decimal(1500)


def test_august_keeps_the_old_fixed_overtime_allowance(db):
    e = _emp(db, "N000E")
    p = _period(db, 2026, 8)
    assert _line(db, p, e).overtime_allowance == Decimal(1500)


def test_partial_month_keeps_the_old_days_proration(db):
    e = _emp(db, "N000F")
    e.hired_on = dt.date(2026, 9, 16)  # 15/30 天，仍依原規則按在職天數
    p = _period(db, 2026, 9)
    _attendance(db, p, e, 8)
    assert _line(db, p, e).overtime_allowance == Decimal(750)


def test_leave_cancels_attendance_bonus_but_preserves_prorated_overtime_allowance(db):
    e = _emp(db, "N000G")
    p = _period(db, 2026, 9)
    lt = db.scalars(select(LeaveType).where(
        LeaveType.keeps_attendance_bonus.is_(False))).first()
    db.add(LeaveRecord(period_id=p.id, employee_id=e.id,
                       leave_type_id=lt.id, leave_date=dt.date(2026, 9, 10),
                       minutes=480, full_day=True,
                       keeps_attendance_bonus=False))
    db.add_all([Holiday(date=dt.date(2026, 9, day), day_type="國定假日")
                for day in (25, 28)])
    for day in range(1, 19):
        if day != 10:
            _attendance(db, p, e, 2 if day == 18 else 8, day)
    line = _line(db, p, e)
    assert line.normal_hours == 130
    assert line.attendance_allowance == Decimal(0)
    assert line.overtime_allowance == Decimal(1219)


def test_lateness_still_does_not_reduce_overtime_allowance(db):
    e = _emp(db, "N000H")
    p = _period(db, 2026, 9)
    for day in range(1, 23):
        _attendance(db, p, e, 8, day)
    row = db.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == p.id,
        AttendanceDay.employee_id == e.id,
        AttendanceDay.work_date == dt.date(2026, 9, 1))).one()
    row.late_minutes = 60
    assert _line(db, p, e).overtime_allowance == Decimal(1500)

def test_shift_allowance_counts_towards_the_agreed_salary(db):
    """固定給與，要進約定薪資 —— 它是四張保險級距表的查表基準。"""
    e = _emp(db, "N001")
    assert e.agreed_salary == Decimal(32500), "28500+1000+1500+1500"


def test_agreed_salary_moves_up_one_bracket(db):
    """加了輪班津貼之後投保級距會往上跳，這是預期中的。"""
    e = _emp(db, "N002")
    without = e.agreed_salary - Decimal(e.shift_allowance)
    assert without == Decimal(31500)
    assert e.agreed_salary == Decimal(32500)


def test_shift_allowance_is_paid_in_full_for_a_full_month(db):
    e = _emp(db, "N003")
    line = _line(db, _period(db, 2026, 9), e)
    assert line.shift_allowance == Decimal(1000)


def test_shift_allowance_is_prorated_for_a_partial_month(db):
    """月中到職按比例，和主管加給同一種處理方式。"""
    e = _emp(db, "N004")
    e.hired_on = dt.date(2026, 9, 16)
    db.flush()
    line = _line(db, _period(db, 2026, 9), e)
    assert 0 < line.shift_allowance < Decimal(1000)


# ═══════════════════════════════════════════════════════════════════
#  幹部評分獎金
# ═══════════════════════════════════════════════════════════════════

def _score(db, period, emp, culture=40, communication=10, environment=10,
           teaching=30, service=10):
    row = SupervisorScore(period_id=period.id, employee_id=emp.id,
                          culture=culture, communication=communication,
                          environment=environment, teaching=teaching,
                          service=service)
    db.add(row)
    db.flush()
    return row


def test_full_marks_pays_the_whole_bonus(db):
    e = _emp(db, "N010")
    p = _period(db, 2026, 9)
    _score(db, p, e)
    assert _line(db, p, e).score_bonus == Decimal(5000)


def test_eighty_percent_pays_four_thousand(db):
    """主管給 80 分 → 5000 × 80% ＝ 4000。"""
    e = _emp(db, "N011")
    p = _period(db, 2026, 9)
    _score(db, p, e, culture=30, communication=8, environment=10,
           teaching=25, service=7)
    assert _line(db, p, e).score_bonus == Decimal(4000)


def test_each_item_is_capped_at_its_own_limit(db):
    """貫徹公司文化上限 40，填 99 也只算 40。"""
    row = SupervisorScore(culture=99, communication=10, environment=10,
                          teaching=30, service=10)
    assert row.total == 100


def test_no_score_row_means_no_bonus_and_a_warning(db):
    """沒評分 ≠ 0 分：獎金是 0，但要出警告叫主管回來打分。"""
    e = _emp(db, "N012")
    p = _period(db, 2026, 9)
    res = payroll_svc.run(db, p)
    line = db.scalars(select(PayrollLine).where(
        PayrollLine.period_id == p.id,
        PayrollLine.employee_id == e.id)).first()
    assert line.score_bonus == Decimal(0)
    assert any("N012" in w and "評分" in w for w in res.warnings)


def test_a_real_zero_score_gets_no_warning(db):
    """真的評 0 分就不該再叫主管去打分。"""
    e = _emp(db, "N013")
    p = _period(db, 2026, 9)
    _score(db, p, e, 0, 0, 0, 0, 0)
    res = payroll_svc.run(db, p)
    assert not any("N013" in w for w in res.warnings)


def test_parttime_has_no_score_bonus(db):
    e = _emp(db, "N014", fulltime=False)
    p = _period(db, 2026, 9)
    _score(db, p, e)
    assert _line(db, p, e).score_bonus == Decimal(0)


def test_august_gets_no_score_bonus_at_all(db):
    """新制 2026-09 起。8 月重新試算不能多出這一筆。"""
    e = _emp(db, "N015")
    p = _period(db, 2026, 8)
    _score(db, p, e)
    res = payroll_svc.run(db, p)
    line = db.scalars(select(PayrollLine).where(
        PayrollLine.period_id == p.id,
        PayrollLine.employee_id == e.id)).first()
    assert line.score_bonus == Decimal(0)
    assert not any("評分" in w for w in res.warnings), "8 月也不該叫主管去打分"


def test_the_bonus_is_included_in_gross_pay(db):
    e = _emp(db, "N016")
    p = _period(db, 2026, 9)
    _score(db, p, e)
    line = _line(db, p, e)
    assert line.score_bonus == Decimal(5000)
    assert line.shift_allowance == Decimal(1000)
    parts = (line.base_pay + line.attendance_allowance + line.overtime_allowance
             + line.shift_allowance + line.score_bonus)
    assert line.gross_fulltime >= parts


# ═══════════════════════════════════════════════════════════════════
#  生效年月：8 月不能被 9 月的新制改到
# ═══════════════════════════════════════════════════════════════════

def test_shift_allowance_is_ignored_before_it_takes_effect(db):
    """主管在 9 月把輪班津貼填進員工資料，8 月重新試算不能跟著多一筆。"""
    e = _emp(db, "N020")
    line = _line(db, _period(db, 2026, 8), e)
    assert line.shift_allowance == Decimal(0)


def test_the_insurance_bracket_does_not_jump_in_august(db):
    """更重要的是投保級距不能跳 —— 那是已經向勞保局申報過的數字。"""
    e = _emp(db, "N021", insured=True)
    aug = _line(db, _period(db, 2026, 8), e)
    sep = _line(db, _period(db, 2026, 9), e)
    assert aug.labor_salary == Decimal(31800), "8 月維持 31,800"
    assert sep.labor_salary == Decimal(33300), "9 月才跳到 33,300"
    assert aug.health_salary == Decimal(31800)
    assert sep.health_salary == Decimal(33300)


def test_the_hourly_rate_used_for_overtime_does_not_change_in_august(db):
    """加班費、請假扣薪、遲到扣薪都是用時薪算的，時薪也不能在 8 月變。"""
    e = _emp(db, "N022")
    assert e.effective_hourly_at(2026, 8) == Decimal(31500 - 1500) / 30 / 8
    assert e.effective_hourly_at(2026, 9) == Decimal(32500 - 1500) / 30 / 8


def test_agreed_salary_at_covers_both_sides_of_the_boundary(db):
    e = _emp(db, "N023")
    assert e.agreed_salary_at(2026, 8) == Decimal(31500)
    assert e.agreed_salary_at(2026, 9) == Decimal(32500)
    assert e.agreed_salary_at(2027, 1) == Decimal(32500)
    assert e.agreed_salary == Decimal(32500), "不帶月份的版本是「目前」的值"


def test_every_column_of_august_is_unchanged(db):
    """整列逐欄比對：把輪班津貼從 0 改成 1,000，8 月每一欄都不能動。"""
    cols = [c.name for c in PayrollLine.__table__.columns
            if c.name not in ("id", "period_id", "employee_id")]
    e = _emp(db, "N024")
    e.shift_allowance = Decimal(0)
    db.flush()
    p = _period(db, 2026, 8)
    before = {c: getattr(_line(db, p, e), c) for c in cols}

    e.shift_allowance = Decimal(1000)
    db.flush()
    after = {c: getattr(_line(db, p, e), c) for c in cols}
    assert before == after, \
        f"這些欄位變了：{[c for c in cols if before[c] != after[c]]}"
