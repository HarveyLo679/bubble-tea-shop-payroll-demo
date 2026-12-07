# -*- coding: utf-8 -*-
"""全勤津貼與遲到。

  當月遲到累計超過門檻 → **只有全勤津貼不發**，加班津貼照發，
  而且只適用正職（2026-09-17 使用者更正）。
  計時人員的薪水本來就照時數算，遲到那幾分鐘已經扣過一次，
  再拿掉津貼等於同一件事罰兩次。

  「扣全勤」的假只取消全勤津貼。
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AttendanceDay, Employee, PayPeriod, Policy, RateSet
from app.services import payroll as payroll_svc
from app.services import policy as policy_svc

GRACE = 30


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def period(db):
    rates = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=2026, month=7, rate_set_id=rates.id)
    db.add(p)
    db.flush()
    return p


def _emp(db, code, fulltime=True, **kw):
    kw.setdefault("hired_on", dt.date(2025, 1, 1))
    kw.setdefault("attendance_allowance", Decimal(1500))
    kw.setdefault("overtime_allowance", Decimal(1500))
    if fulltime:
        kw.setdefault("employment_type", "正職")
        kw.setdefault("base_monthly", Decimal(36000))
    else:
        kw.setdefault("employment_type", "計時")
        kw.setdefault("hourly_rate", Decimal(200))
        kw.setdefault("hours_per_day", 8)
        kw.setdefault("days_per_week", 5)
    e = Employee(code=code, name=f"全勤{code}", **kw)
    db.add(e)
    db.flush()
    return e


def _late(db, period, emp, minutes):
    db.add(AttendanceDay(period_id=period.id, employee_id=emp.id,
                         work_date=dt.date(2026, 7, 1), day_type="平日",
                         late_minutes=minutes, break_late_minutes=0,
                         actual_hours=8, normal_hours=8))
    db.flush()


def _line(db, period, emp):
    payroll_svc.run(db, period)
    return {e.code: l for l, e in payroll_svc.lines_for(db, period)}[emp.code]


def test_the_switch_is_on_by_default(db):
    """主管確認過的規則，預設就要是開的。"""
    assert policy_svc.flag(db, "late_affects_attendance_bonus") is True


def test_fulltime_over_the_threshold_loses_only_the_attendance_bonus(db, period):
    """遲到超過門檻**只扣全勤**，加班津貼照發。

    2026-09-17 使用者更正：以前比照「請假扣全勤」把加班津貼一起拿掉，
    是多扣的。未滿月與扣全勤的請假仍然兩項一起（見下面兩條）。
    """
    e = _emp(db, "AB01")
    _late(db, period, e, GRACE + 1)
    line = _line(db, period, e)
    assert line.late_paid_minutes == GRACE + 1
    assert line.attendance_allowance == 0, "遲到超過門檻就不發全勤"
    assert line.overtime_allowance == Decimal(1500), "加班津貼照發"


def test_fulltime_within_the_threshold_keeps_both(db, period):
    e = _emp(db, "AB02")
    _late(db, period, e, GRACE)          # 剛好在門檻上，不算超過
    line = _line(db, period, e)
    assert line.late_paid_minutes == 0
    assert line.attendance_allowance == Decimal(1500)
    assert line.overtime_allowance == Decimal(1500)


def test_parttime_keeps_the_allowance_even_when_late(db, period):
    """僅限正職：計時人員遲到照樣拿津貼，但遲到那幾分鐘還是照扣。"""
    e = _emp(db, "AB03", fulltime=False)
    _late(db, period, e, GRACE + 60)
    line = _line(db, period, e)
    assert line.late_paid_minutes == GRACE + 60
    assert line.late_deduction < 0, "遲到的錢還是要扣"
    assert line.attendance_allowance == Decimal(1500), "計時人員不因遲到扣津貼"
    assert line.overtime_allowance == Decimal(1500)


def test_turning_the_switch_off_restores_the_allowance(db, period):
    """店裡哪天改主意，設定頁關掉就好，不用改程式。"""
    row = db.scalars(select(Policy).where(
        Policy.key == "late_affects_attendance_bonus")).first()
    row.value = 0
    db.flush()
    e = _emp(db, "AB04")
    _late(db, period, e, GRACE + 1)
    line = _line(db, period, e)
    assert line.attendance_allowance == Decimal(1500)
    assert line.overtime_allowance == Decimal(1500)


def test_upgrade_turns_the_switch_on_for_an_existing_database(db):
    """既有資料庫升級時要自動打開；主管之後自己關掉不會被再打開。"""
    row = db.scalars(select(Policy).where(
        Policy.key == "late_affects_attendance_bonus")).first()
    marker = db.scalars(select(Policy).where(
        Policy.key == "_applied_migrations")).first()
    row.value, marker.value = 0, 1          # 回到升級前的樣子
    db.flush()

    policy_svc.ensure_defaults(db)
    assert row.value == 1, "升級要自動打開"

    row.value = 0                            # 主管自己關掉
    db.flush()
    policy_svc.ensure_defaults(db)
    assert row.value == 0, "已經套用過的改版不會再動它"


def test_upgrade_refreshes_the_label_and_note(db):
    """規則改版之後，設定頁的名稱和說明要跟著更新 —— 值是主管的，不能動。"""
    row = db.scalars(select(Policy).where(
        Policy.key == "late_affects_attendance_bonus")).first()
    row.label, row.note, row.value = "舊名稱", "舊說明", 0
    db.flush()
    policy_svc.ensure_defaults(db)
    assert row.label == "遲到影響全勤津貼（僅正職）"
    assert "只對正職有效" in row.note
    assert row.value == 0, "說明可以更新，主管調過的值不能被蓋掉"


def test_leave_only_cancels_attendance_bonus_under_fixed_allowance(db, period):
    from app.models import LeaveRecord, LeaveType
    lt = db.scalars(select(LeaveType)
                    .where(LeaveType.keeps_attendance_bonus.is_(False))).first()
    assert lt is not None, "要有一種會扣全勤的假別才驗得下去"

    e = _emp(db, "AB09")
    db.add(LeaveRecord(period_id=period.id, employee_id=e.id,
                       leave_type_id=lt.id, leave_date=dt.date(2026, 7, 10),
                       minutes=480, full_day=True,
                       keeps_attendance_bonus=False))
    db.flush()
    line = _line(db, period, e)
    assert line.attendance_allowance == 0, "扣全勤的假 → 全勤不發"
    assert line.overtime_allowance == Decimal(1500)
