# -*- coding: utf-8 -*-
"""二代健保補充保費：每個人都要能自己填。

實際要扣多少以健保署核定為準 —— 高額獎金、兼職所得、執行業務收入、
股利、利息、租金這些系統看不到，算不出來，所以一定要能手填。
"""
from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Adjustment, Employee, PayPeriod, RateSet
from app.routers.payroll import supplement_fees
from app.services import payroll as payroll_svc


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def period(db):
    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=2026, month=7, rate_set_id=rs.id)
    db.add(p)
    db.flush()
    return p


@pytest.fixture
def people(db):
    out = []
    for i in range(3):
        e = Employee(code=f"SP{i}", name=f"補充保費測試{i}", employment_type="計時",
                     hourly_rate=Decimal(200), hours_per_day=8, days_per_week=5,
                     hired_on=dt.date(2025, 1, 1), insured_on=dt.date(2025, 1, 1),
                     health_insured_on=dt.date(2025, 1, 1))
        db.add(e)
        out.append(e)
    db.flush()
    return out


class _Req:
    """只需要 form() 和 session，不用真的起 HTTP。"""
    def __init__(self, data):
        self._data = data
        self.session = {}

    async def form(self):
        return self._data


def _post(db, period, data):
    return asyncio.run(supplement_fees(period.id, _Req(data), db))


def _fees(db, period):
    return {a.employee_id: Decimal(a.amount) for a in db.scalars(
        select(Adjustment).where(Adjustment.period_id == period.id,
                                 Adjustment.kind == "代扣補充保費")).all()}


def test_amount_typed_as_positive_is_stored_as_a_deduction(db, period, people):
    """畫面上填正數，存成負數 —— 主管不用去想正負號。"""
    _post(db, period, {f"fee_{people[0].id}": "123",
                       f"fee_{people[1].id}": "456"})
    fees = _fees(db, period)
    assert fees[people[0].id] == -123
    assert fees[people[1].id] == -456
    assert people[2].id not in fees, "沒填的人不該留紀錄"


def test_zero_or_blank_clears_the_row(db, period, people):
    _post(db, period, {f"fee_{people[0].id}": "123"})
    assert _fees(db, period)[people[0].id] == -123

    _post(db, period, {f"fee_{people[0].id}": "0"})
    assert people[0].id not in _fees(db, period)

    _post(db, period, {f"fee_{people[0].id}": "123"})
    _post(db, period, {f"fee_{people[0].id}": ""})
    assert people[0].id not in _fees(db, period)


def test_editing_updates_in_place_instead_of_piling_up(db, period, people):
    for v in ("100", "200", "300"):
        _post(db, period, {f"fee_{people[0].id}": v})
    rows = db.scalars(select(Adjustment).where(
        Adjustment.period_id == period.id,
        Adjustment.kind == "代扣補充保費")).all()
    assert len(rows) == 1, "改三次不該變成三筆"
    assert Decimal(rows[0].amount) == -300


def test_duplicate_rows_from_the_adjustments_page_are_merged(db, period, people):
    """主管也可能在「加減項」頁登過一筆，存檔時要收斂成一筆。

    不收斂的話畫面顯示的是加總、存回去卻只改到其中一筆，數字會對不起來。
    """
    for amount in (-50, -70):
        db.add(Adjustment(period_id=period.id, employee_id=people[0].id,
                          kind="代扣補充保費", amount=amount))
    db.flush()

    _post(db, period, {f"fee_{people[0].id}": "200"})
    rows = db.scalars(select(Adjustment).where(
        Adjustment.period_id == period.id,
        Adjustment.kind == "代扣補充保費")).all()
    assert len(rows) == 1
    assert Decimal(rows[0].amount) == -200


def test_garbage_input_is_ignored_not_crashed(db, period, people):
    _post(db, period, {f"fee_{people[0].id}": "abc",
                       f"fee_{people[1].id}": "1,200"})
    fees = _fees(db, period)
    assert people[0].id not in fees
    assert fees[people[1].id] == -1200, "千分位逗號要吃得下"


def test_negative_input_is_treated_as_a_deduction_too(db, period, people):
    """主管填 -123 也當成扣 123，不會變成加項。"""
    _post(db, period, {f"fee_{people[0].id}": "-123"})
    assert _fees(db, period)[people[0].id] == -123


def test_locked_period_is_not_modified(db, period, people):
    _post(db, period, {f"fee_{people[0].id}": "123"})
    period.locked = True
    db.flush()
    _post(db, period, {f"fee_{people[0].id}": "999"})
    assert _fees(db, period)[people[0].id] == -123


def test_the_fee_reaches_the_payroll_line(db, period, people):
    """存完再重新試算，代扣要進到清冊並扣掉轉帳金額。"""
    _post(db, period, {f"fee_{people[0].id}": "300"})
    payroll_svc.run(db, period)
    line = {e.code: l for l, e in payroll_svc.lines_for(db, period)}[people[0].code]
    assert line.supplement_fee == -300
