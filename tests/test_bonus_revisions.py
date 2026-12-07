# -*- coding: utf-8 -*-
"""獎金級距的生效年月。

規則改版不能直接改數字：級距表是全域的，改下去連已經結算過的月份重新
試算都會跟著變 —— 7 月發出去的薪水在帳上會變成另一個數字。所以新規則是
**新增一套、標上生效年月**，舊月份繼續查到舊的那一套。
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import BonusRule, Employee, PayPeriod, RateSet
from app.services import bonus as bonus_svc


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


def _period(db, year, month, revenue):
    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=year, month=month, rate_set_id=rs.id,
                  revenue=Decimal(revenue), target_divisor=1)
    db.add(p)
    db.flush()
    return p


@pytest.fixture
def worker(db):
    e = Employee(code="BR01", name="達標測試", employment_type="正職",
                 base_monthly=Decimal(28500), hired_on=dt.date(2024, 1, 1))
    db.add(e)
    db.flush()
    return e


def _target(db, period, emp):
    res = bonus_svc.calculate(db, period, [emp])
    return next(l.target for l in res.lines if l.employee_id == emp.id)


# 營業額 → (8月該拿多少, 9月該拿多少)
CASES = [
    (1_050_000, 5000, 3000),
    (1_150_000, 6000, 4000),
    (1_250_000, 7000, 5000),
    (1_350_000, 8000, 8000),      # 130~140 萬不變
    (1_450_000, 9000, 9000),
    (1_550_000, 10000, 10000),
    (1_650_000, 11000, 10000),    # 封頂
    (1_750_000, 12000, 10000),    # 封頂
]


@pytest.mark.parametrize("revenue,before,after", CASES)
def test_august_keeps_the_old_amounts(db, worker, revenue, before, after):
    """9 月改了規則，8 月重新試算出來的數字**必須完全沒變**。"""
    p = _period(db, 2026, 8, revenue)
    assert _target(db, p, worker) == Decimal(before)


@pytest.mark.parametrize("revenue,before,after", CASES)
def test_september_uses_the_new_amounts(db, worker, revenue, before, after):
    p = _period(db, 2026, 9, revenue)
    assert _target(db, p, worker) == Decimal(after)


def test_october_still_uses_the_september_revision(db, worker):
    """生效年月是「從這個月開始」，不是「只有這個月」。"""
    assert _target(db, _period(db, 2026, 10, 1_050_000), worker) == Decimal(3000)
    assert _target(db, _period(db, 2027, 3, 1_750_000), worker) == Decimal(10000)


def test_the_two_revisions_both_exist(db):
    ym = sorted({r.effective_ym for r in db.scalars(
        select(BonusRule).where(BonusRule.kind == "target")).all()})
    assert ym == [0, 202609], "第一版和 2026-09 改版都要在"


def test_revisions_are_only_seeded_once(db):
    """重複啟動不能一直長出新的級距。"""
    from app import seed
    before = db.scalar(select(BonusRule.id).where(
        BonusRule.kind == "target", BonusRule.effective_ym == 202609))
    assert before is not None
    added = seed.seed_bonus_revisions(db)
    assert added == 0


def test_manager_and_zero_review_are_untouched(db, worker):
    """這次只改達標獎金，另外兩種獎金在 8 月和 9 月要一樣。"""
    aug = bonus_svc.calculate(db, _period(db, 2026, 8, 1_250_000), [worker])
    sep = bonus_svc.calculate(db, _period(db, 2026, 9, 1_250_000), [worker])
    assert aug.zero_review_pool == sep.zero_review_pool
    a = next(l for l in aug.lines if l.employee_id == worker.id)
    s = next(l for l in sep.lines if l.employee_id == worker.id)
    assert a.manager == s.manager
    assert a.zero_review == s.zero_review
