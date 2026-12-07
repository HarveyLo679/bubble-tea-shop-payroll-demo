# -*- coding: utf-8 -*-
"""半小時取整、連續出勤加班、忘打卡（2026-08-16 核可的 3-1 / 3-2 / 3-3）。"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import (AttendanceDay, Employee, PayPeriod, PunchRecord,
                        RateSet, ShiftTemplate, WorkShift)
from app.services import attendance as att
from app.services import shifts as shift_svc

T = dt.time


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def rates(db):
    return db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()


def _period(db, rates, month=8):
    p = PayPeriod(year=2026, month=month, rate_set_id=rates.id)
    db.add(p)
    db.flush()
    return p


def _emp(db, code, fulltime=False):
    kw = (dict(employment_type="正職", base_monthly=Decimal(33000),
               attendance_allowance=Decimal(1500)) if fulltime
          else dict(employment_type="計時", hourly_rate=Decimal(196),
                    hours_per_day=8, days_per_week=5))
    e = Employee(code=code, name=f"測試{code}", hired_on=dt.date(2025, 1, 1), **kw)
    db.add(e)
    db.flush()
    return e


def _punch(db, p, e, day, pin, pout):
    db.add(PunchRecord(period_id=p.id, employee_id=e.id, employee_code=e.code,
                       work_date=day, punch_in=pin, punch_out=pout))


# ═══════════════════════════════════════════════════════════════════
#  3-1 半小時取整：上班無條件進位、下班無條件捨去
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("punch,late", [
    ((9, 50), 0), ((9, 59), 0), ((10, 0), 0),
    ((10, 1), 1), ((10, 29), 29), ((10, 30), 30), ((11, 5), 65),
])
def test_clock_in_always_starts_at_the_shift(punch, late):
    """計薪一律從班表開始：早到不多給，**晚到也不扣當天時數**。

    遲到只記分鐘，由每月門檻統一處理 —— 一個月遲到 1 分鐘不該
    莫名其妙少領半小時的錢。
    """
    r = att.resolve_times(T(*punch), T(18, 30), T(10, 0), T(18, 30), "排班表")
    assert r.effective_in == T(10, 0)
    assert r.late_minutes == late


@pytest.mark.parametrize("punch,expect", [
    # 15 分鐘制：被捨掉的零頭最多 14 分鐘
    ((13, 0), (13, 0)), ((13, 5), (13, 0)), ((13, 14), (13, 0)),
    ((13, 20), (13, 15)), ((13, 29), (13, 15)),
    ((13, 30), (13, 30)), ((13, 35), (13, 30)), ((13, 46), (13, 45)),
    ((15, 4), (15, 0)),
])
def test_clock_out_rounds_down(punch, expect):
    """晚幾分鐘走不會多給，真的多做滿半小時才算進去。"""
    assert att.floor_to_boundary(T(*punch)) == T(*expect)


def test_extra_hour_is_paid_but_is_not_overtime(db, rates):
    """班表 14:00 下班、15:04 打卡 → 算 15:00，那一小時照正常時薪，不是加班。"""
    p = _period(db, rates)
    e = _emp(db, "R01")
    shift_svc.ensure_defaults(db)
    db.add(WorkShift(employee_id=e.id, work_date=dt.date(2026, 8, 3),
                     start_time=T(10, 0), end_time=T(14, 0), source="人工"))
    _punch(db, p, e, dt.date(2026, 8, 3), T(10, 0), T(15, 4))
    db.flush()
    att.rebuild_attendance(db, p)

    row = db.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == p.id)).first()
    assert row.effective_out == T(15, 0), "15:04 要算成 15:00"
    assert row.break_minutes == 30            # 在店 5 小時 → 扣 30 分
    assert row.actual_hours == 4.5
    assert row.ot_hours == 0.0, "沒超過 8 小時就不是加班"
    assert row.ot_pay == 0


def test_early_arrival_never_starts_before_the_shift(db):
    """9:20 打卡、10:00 的班 → 仍從 10:00 起算，不會變成 9:30。"""
    r = att.resolve_times(T(9, 20), T(18, 30), T(10, 0), T(18, 30), "排班表")
    assert r.effective_in == T(10, 0)
    assert r.late_minutes == 0


# ═══════════════════════════════════════════════════════════════════
#  連續出勤天數：只記錄，不影響薪資
#
#  店裡採四週變形工時（勞基法 §30-1，餐飲業為指定行業）：每 2 週至少
#  2 日例假、每 4 週例假＋休息日至少 8 日 —— 沒有「每 7 日休一天」，
#  所以連上第 6、7 天就是普通工作日，不必給加班費。
#  2026-08-19 依主管確認的工時制度移除原本的第 6、7 天加班規則。
# ═══════════════════════════════════════════════════════════════════

def test_consecutive_index_counts_backwards():
    days = {dt.date(2026, 7, 30), dt.date(2026, 7, 31),
            dt.date(2026, 8, 1), dt.date(2026, 8, 2)}
    assert att.consecutive_index(days, dt.date(2026, 8, 2)) == 4
    assert att.consecutive_index(days, dt.date(2026, 7, 30)) == 1
    assert att.consecutive_index(days, dt.date(2026, 8, 3)) == 0


def _seven_days(db, rates, e):
    """7/28~7/31 + 8/1~8/3，故意跨月。"""
    p7, p8 = _period(db, rates, 7), _period(db, rates, 8)
    for d in (28, 29, 30, 31):
        _punch(db, p7, e, dt.date(2026, 7, d), T(10, 0), T(18, 30))
    for d in (1, 2, 3):
        _punch(db, p8, e, dt.date(2026, 8, d), T(10, 0), T(18, 30))
    db.flush()
    att.rebuild_attendance(db, p7)
    att.rebuild_attendance(db, p8)
    db.flush()
    return {r.work_date: r for r in db.scalars(select(AttendanceDay).where(
        AttendanceDay.employee_id == e.id)).all()}


def test_consecutive_days_are_counted_but_cost_nothing(db, rates):
    """連續天數跨月接續算，但第 6、7 天不會變成休息日、不產生加班費。

    這正是四週變形工時的重點：連上七天照樣是普通工作日。
    """
    e = _emp(db, "R10", fulltime=True)
    rows = _seven_days(db, rates, e)

    assert rows[dt.date(2026, 8, 1)].consecutive_day == 5
    assert rows[dt.date(2026, 8, 2)].consecutive_day == 6
    assert rows[dt.date(2026, 8, 3)].consecutive_day == 7

    for r in rows.values():
        assert r.day_type == "平日"
        assert r.normal_hours == 8.0
        assert r.ot_hours == 0.0
        assert r.ot_pay == Decimal(0)


def test_consecutive_counter_also_covers_hourly_staff(db, rates):
    """既然只是提示，計時人員也一樣要看得到連續天數。"""
    e = _emp(db, "R11", fulltime=False)
    rows = _seven_days(db, rates, e)
    assert rows[dt.date(2026, 8, 3)].consecutive_day == 7
    for r in rows.values():
        assert r.day_type == "平日"
        assert r.ot_pay == 0


def test_a_day_off_resets_the_streak(db, rates):
    """中間休一天，連續就重新算。"""
    e = _emp(db, "R12", fulltime=True)
    p = _period(db, rates)
    for d in (1, 2, 3, 4, 5, 7, 8):          # 8/6 沒上班
        _punch(db, p, e, dt.date(2026, 8, d), T(10, 0), T(18, 30))
    db.flush()
    att.rebuild_attendance(db, p)
    rows = {r.work_date: r for r in db.scalars(select(AttendanceDay).where(
        AttendanceDay.employee_id == e.id)).all()}
    assert rows[dt.date(2026, 8, 5)].consecutive_day == 5
    assert rows[dt.date(2026, 8, 7)].consecutive_day == 1
    assert rows[dt.date(2026, 8, 8)].consecutive_day == 2
    assert all(r.day_type == "平日" for r in rows.values())


def test_declared_holiday_still_wins(db, rates):
    """要用假日倍率就到「假日認定」指定 —— 那才是唯一的入口。"""
    from app.models import Holiday
    e = _emp(db, "R13", fulltime=True)
    db.add(Holiday(date=dt.date(2026, 8, 2), day_type="國定假日", name="測試"))
    db.flush()
    rows = _seven_days(db, rates, e)
    assert rows[dt.date(2026, 8, 2)].day_type == "國定假日"
    assert rows[dt.date(2026, 8, 2)].ot_pay > 0


def test_twelve_days_straight_cost_no_overtime(db, rates):
    """四週變形下連上 12 天是合法的，整段不該冒出任何加班費。"""
    e = _emp(db, "R14", fulltime=True)
    p = _period(db, rates)
    for d in range(1, 13):
        _punch(db, p, e, dt.date(2026, 8, d), T(10, 0), T(18, 30))
    db.flush()
    att.rebuild_attendance(db, p)
    rows = db.scalars(select(AttendanceDay)
                      .where(AttendanceDay.employee_id == e.id)).all()
    assert len(rows) == 12
    assert sum(r.ot_pay for r in rows) == Decimal(0)
    assert all(r.day_type == "平日" for r in rows)
    assert max(r.consecutive_day for r in rows) == 12


# ═══════════════════════════════════════════════════════════════════
#  3-3 忘打卡 / 排班未出勤
# ═══════════════════════════════════════════════════════════════════

def _with_shift(db, e, day, start=T(10, 0), end=T(18, 30)):
    db.add(WorkShift(employee_id=e.id, work_date=day,
                     start_time=start, end_time=end, source="人工"))
    db.flush()


def test_missing_clock_out_uses_the_schedule(db, rates):
    """只有上班卡時，用班表的下班時間補上並標記忘打卡。"""
    p = _period(db, rates)
    e = _emp(db, "R20")
    _with_shift(db, e, dt.date(2026, 8, 4))
    _punch(db, p, e, dt.date(2026, 8, 4), T(10, 0), None)
    db.flush()
    stats = att.rebuild_attendance(db, p)

    row = db.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == p.id)).first()
    assert row.attendance_flag == "忘打卡"
    assert row.punch_out == T(18, 30)
    assert row.actual_hours == 8.0
    assert stats["forgot"] == 1
    assert any("沒打下班卡" in w for w in stats["warnings"])


def test_missing_clock_out_without_a_schedule_stays_zero(db, rates):
    """沒排班可以參考就先算 0，不能亂猜。"""
    p = _period(db, rates)
    e = _emp(db, "R21")
    _punch(db, p, e, dt.date(2026, 8, 6), T(10, 0), None)
    db.flush()
    att.rebuild_attendance(db, p)
    row = db.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == p.id)).first()
    assert row.attendance_flag == "未打下班卡"
    assert row.actual_hours == 0.0


def test_scheduled_but_no_punch_is_listed(db, rates):
    """排了班卻完全沒打卡的日子要出現在出勤表，讓主管判斷請假或缺工。"""
    p = _period(db, rates)
    e = _emp(db, "R22")
    _with_shift(db, e, dt.date(2026, 8, 5))
    db.flush()
    stats = att.rebuild_attendance(db, p)

    row = db.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == p.id)).first()
    assert row is not None, "缺工不能整個消失"
    assert row.attendance_flag == "排班未出勤"
    assert row.actual_hours == 0.0
    assert stats["absent"] == 1
    assert any("請假、缺工" in w for w in stats["warnings"])


def test_absent_rows_are_not_deleted_as_orphans(db, rates):
    """排班未出勤的列沒有打卡紀錄，不能被『清掉沒打卡的舊資料』誤刪。"""
    p = _period(db, rates)
    e = _emp(db, "R23")
    _with_shift(db, e, dt.date(2026, 8, 5))
    db.flush()
    att.rebuild_attendance(db, p)
    stats = att.rebuild_attendance(db, p)          # 再跑一次
    assert stats["removed"] == 0
    assert db.scalars(select(AttendanceDay)
                      .where(AttendanceDay.period_id == p.id)).first() is not None
