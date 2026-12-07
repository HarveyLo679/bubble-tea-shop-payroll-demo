# -*- coding: utf-8 -*-
"""零差評獎金的分配基數：實際到班時數（含加班）。

2026-09-23 使用者確認：以前只用 normal_hours，而它有兩個上限 ——
每天超過 8 小時的部分歸到 ot_hours，休息日／例假日／國定假日出勤則整天
都是 ot_hours。那些時間人確實在店裡卻分不到零差評，有加班的人被稀釋掉。
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AttendanceDay, Employee, PayPeriod, RateSet
from app.services import bonus as bonus_svc


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def period(db):
    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=2026, month=8, rate_set_id=rs.id,
                  revenue=Decimal(1_250_000), bad_reviews=0, target_divisor=1)
    db.add(p)
    db.flush()
    return p


def _pt(db, code):
    e = Employee(code=code, name=f"零差評{code}", employment_type="計時",
                 hourly_rate=Decimal(200), hours_per_day=8, days_per_week=5,
                 hired_on=dt.date(2024, 1, 1))
    db.add(e)
    db.flush()
    return e


def _day(db, period, emp, day, normal, ot=0.0):
    db.add(AttendanceDay(period_id=period.id, employee_id=emp.id,
                         work_date=dt.date(2026, 8, day), day_type="平日",
                         normal_hours=normal, ot_hours=ot))
    db.flush()


def _share(db, period, people):
    res = bonus_svc.calculate(db, period, people)
    return {l.employee_id: l.zero_review for l in res.lines}


def test_overtime_hours_count_towards_the_split(db, period):
    """兩個人正常班時數一樣，其中一個有加班 —— 有加班的要分得比較多。"""
    a, b = _pt(db, "ZR01"), _pt(db, "ZR02")
    _day(db, period, a, 3, 8.0)
    _day(db, period, b, 3, 8.0, ot=2.0)
    got = _share(db, period, [a, b])
    assert got[b.id] > got[a.id], "有加班的人到班時數比較多，應該分比較多"


def test_hours_on_a_rest_day_are_not_thrown_away(db, period):
    """休息日出勤整天都記在 ot_hours，以前完全分不到零差評。"""
    a, b = _pt(db, "ZR03"), _pt(db, "ZR04")
    _day(db, period, a, 3, 8.0)
    db.add(AttendanceDay(period_id=period.id, employee_id=b.id,
                         work_date=dt.date(2026, 8, 3), day_type="休息日",
                         normal_hours=0.0, ot_hours=8.0))
    db.flush()
    got = _share(db, period, [a, b])
    assert got[b.id] > 0, "休息日上班的時數也要算進零差評"
    assert got[a.id] == got[b.id], "兩人到班時數都是 8 小時，應該一樣多"


def test_the_pool_is_fully_distributed(db, period):
    """換了基數之後，獎金池的總額不該改變。"""
    people = [_pt(db, f"ZR1{i}") for i in range(3)]
    for i, e in enumerate(people):
        _day(db, period, e, 3 + i, 6.0 + i, ot=float(i))
    res = bonus_svc.calculate(db, period, people)
    got = sum(l.zero_review for l in res.lines)
    assert abs(got - res.pool_parttime) <= 2, "逐人四捨五入的誤差只能是幾塊錢"


def test_paid_hours_is_normal_plus_overtime(db, period):
    a = _pt(db, "ZR20")
    _day(db, period, a, 3, 8.0, ot=2.5)
    _day(db, period, a, 4, 7.0)
    line = next(l for l in bonus_svc.calculate(db, period, [a]).lines
                if l.employee_id == a.id)
    assert line.normal_hours == 15.0
    assert line.ot_hours == 2.5
    assert line.paid_hours == 17.5


def test_one_persons_extra_hours_dilute_everyone_else(db, period):
    """這就是 8 月那張表的形狀：只有一個人時數變多，其他人等比例變少。"""
    people = [_pt(db, f"ZR3{i}") for i in range(4)]
    for e in people:
        _day(db, period, e, 3, 8.0)
    before = _share(db, period, people)

    _day(db, period, people[0], 4, 0.0, ot=2.0)     # 只有第一個人多 2 小時加班
    after = _share(db, period, people)

    assert after[people[0].id] > before[people[0].id]
    drops = [before[e.id] - after[e.id] for e in people[1:]]
    assert all(d > 0 for d in drops), "其他人全部被稀釋"
    assert max(drops) - min(drops) <= 1, "而且幅度一致（差只來自四捨五入）"
