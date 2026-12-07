# -*- coding: utf-8 -*-
"""設定頁瘦身、里程單價接上政策、班表暱稱一頁填完。"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Employee, Mileage, PayPeriod, Policy, RateSet
from app.services import policy as policy_svc

DEAD = ("break_unit_minutes", "break_split_minutes")


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


class _Req:
    def __init__(self, **fields):
        self.session: dict = {}
        self._fields = {k: str(v) for k, v in fields.items()}

    async def form(self):
        return self._fields

    @property
    def flashes(self):
        return [m["text"] for m in self.session.get("flash", [])]


def _run(coro):
    import asyncio
    return asyncio.run(coro)


# ═══════════════════════════════════════════════════════════════════
#  設定頁不該再出現這兩條寫死的規則
# ═══════════════════════════════════════════════════════════════════

def test_dead_settings_are_gone_from_defaults():
    keys = {k for k, *_ in policy_svc.DEFAULTS}
    for dead in DEAD:
        assert dead not in keys, f"{dead} 不該再出現在設定頁"
        assert dead not in policy_svc.LIMITS
        assert dead in policy_svc.OBSOLETE, "升級時要把舊資料庫裡的那一列刪掉"


def test_upgrade_removes_them_from_an_existing_database(db):
    """主管的資料庫裡本來就有這兩列，升級後要消失。"""
    for key in DEAD:
        if db.scalars(select(Policy).where(Policy.key == key)).first() is None:
            db.add(Policy(key=key, value=30, label="舊的", note=""))
    db.flush()

    policy_svc.ensure_defaults(db)

    for key in DEAD:
        assert db.scalars(select(Policy).where(Policy.key == key)).first() is None


def test_the_constants_themselves_did_not_change():
    """只是把格子拿掉，計算用的數字不能跟著變。"""
    from app.services import attendance as att
    assert att.BREAK_UNIT_MINUTES == 30
    assert att.BREAK_SPLIT_MINUTES == 60


def test_the_settings_that_survive_are_all_live():
    """留在設定頁上的每一個，都要真的被程式讀。"""
    import pathlib
    src = "\n".join(f.read_text() for f in
                    pathlib.Path("app").rglob("*.py")
                    if f.name != "policy.py")
    src += "\n".join(f.read_text() for f in pathlib.Path("app").rglob("*.html"))
    for key, *_ in policy_svc.DEFAULTS:
        assert f'"{key}"' in src, f"{key} 留在設定頁上卻沒有人讀它"


# ═══════════════════════════════════════════════════════════════════
#  里程單價
# ═══════════════════════════════════════════════════════════════════

@pytest.fixture
def worker(db):
    e = Employee(code="M001", name="里程測試", employment_type="計時",
                 hourly_rate=Decimal(200), hours_per_day=8, days_per_week=5,
                 hired_on=dt.date(2025, 1, 1))
    db.add(e)
    db.flush()
    return e


def _period(db, month):
    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=2026, month=month, rate_set_id=rs.id)
    db.add(p)
    db.flush()
    return p


def _set_policy(db, value):
    row = db.scalars(select(Policy)
                     .where(Policy.key == "mileage_per_km")).first()
    if row is None:
        row = Policy(key="mileage_per_km", value=value, label="里程津貼每公里",
                     note="")
        db.add(row)
    row.value = value
    db.flush()


def test_a_fresh_month_follows_the_policy(db):
    """還沒登過里程的月份，預設單價跟著設定走。"""
    from app.routers.month import _mileage_rate
    _set_policy(db, 3)
    assert _mileage_rate(db, {}) == Decimal(3)


def test_an_old_month_keeps_the_rate_it_was_saved_with(db, worker):
    """已經登過里程的月份用當時存下來的單價，不跟著新的預設跑。

    不然以後把預設從 2 元調成 3 元，隨便打開一個還沒鎖定的舊月份按存檔，
    那個月的金額就被偷偷改掉了。
    """
    from app.routers.month import _mileage_rate
    _set_policy(db, 3)
    old = _period(db, 2)
    row = Mileage(period_id=old.id, employee_id=worker.id, km=10,
                  rate=Decimal(2), amount=Decimal(20))
    db.add(row)
    db.flush()
    assert _mileage_rate(db, {worker.id: row}) == Decimal(2)


def test_saving_a_month_uses_the_rate_typed_on_the_page(db, worker):
    """主管在里程那一頁當場改單價，還是照他填的算。"""
    from app.routers import month as month_router
    _set_policy(db, 3)
    p = _period(db, 4)

    _run(month_router.mileage_save(
        p.id, _Req(rate="5", **{f"km_{worker.id}": "12"}), db))
    row = db.scalars(select(Mileage).where(Mileage.period_id == p.id)).first()
    assert row.rate == Decimal(5)
    assert row.amount == Decimal(60), "12 公里 × 5 元"


def test_a_month_saved_with_zero_stays_at_zero(db, worker):
    """存 0 也是「這個月登過了」，不能被當成沒資料而去吃政策預設。"""
    from app.routers.month import _mileage_rate
    _set_policy(db, 5)
    p = _period(db, 6)
    row = Mileage(period_id=p.id, employee_id=worker.id, km=10,
                  rate=Decimal(0), amount=Decimal(0))
    db.add(row)
    db.flush()
    assert _mileage_rate(db, {worker.id: row}) == Decimal(0)


def test_a_negative_rate_is_refused(db, worker):
    """負單價會算出負津貼 —— 等於在薪水裡扣錢，而且看不出是里程扣的。"""
    from app.routers import month as month_router
    p = _period(db, 7)
    req = _Req(rate="-2", **{f"km_{worker.id}": "10"})
    _run(month_router.mileage_save(p.id, req, db))

    assert db.scalars(select(Mileage)
                      .where(Mileage.period_id == p.id)).first() is None
    assert any("負數" in t for t in req.flashes)


def test_zero_rate_can_still_be_saved(db, worker):
    """0 是合法的（那個月不發里程），只有負數要擋。"""
    from app.routers import month as month_router
    p = _period(db, 8)
    _run(month_router.mileage_save(
        p.id, _Req(rate="0", **{f"km_{worker.id}": "10"}), db))
    row = db.scalars(select(Mileage).where(Mileage.period_id == p.id)).first()
    assert row is not None and row.rate == Decimal(0) and row.amount == Decimal(0)


def test_saving_without_a_rate_falls_back_to_the_policy(db, worker):
    from app.routers import month as month_router
    _set_policy(db, 3)
    p = _period(db, 5)

    _run(month_router.mileage_save(
        p.id, _Req(rate="", **{f"km_{worker.id}": "10"}), db))
    row = db.scalars(select(Mileage).where(Mileage.period_id == p.id)).first()
    assert row.rate == Decimal(3)
    assert row.amount == Decimal(30)


# ═══════════════════════════════════════════════════════════════════
#  班表暱稱：一頁填完
# ═══════════════════════════════════════════════════════════════════

@pytest.fixture
def three(db):
    out = []
    for i, (code, active) in enumerate((("N001", True), ("N002", True),
                                        ("N003", False))):
        e = Employee(code=code, name=f"暱稱測試{i}", employment_type="計時",
                     hourly_rate=Decimal(200), hours_per_day=8, days_per_week=5,
                     hired_on=dt.date(2025, 1, 1), active=active,
                     resigned_on=None if active else dt.date(2026, 5, 31))
        db.add(e)
        out.append(e)
    db.flush()
    return out


def test_the_page_lists_people_who_have_left(db, three):
    """年度班表裡有年中離職的人，只列在職名單照樣匯不進來。"""
    rows = db.scalars(select(Employee).order_by(
        Employee.active.desc(), Employee.code)).all()
    assert any(not e.active for e in rows), "離職的人一定要一起列出來"
    assert three[2] in rows


def test_saving_all_nicknames_at_once(db, three):
    from app.routers import people as people_router
    a, b, c = three
    req = _Req(**{f"nick_{a.id}": "小甲", f"nick_{b.id}": "小乙",
                  f"nick_{c.id}": "小丙"})
    _run(people_router.nicknames_save(req, db))

    assert [db.get(Employee, e.id).nickname for e in three] == \
        ["小甲", "小乙", "小丙"]


def test_a_duplicate_nickname_saves_nothing(db, three):
    """撞名的話整份都不存 —— 存一半會留下一個對不到人的爛狀態。"""
    from app.routers import people as people_router
    a, b, c = three
    a.nickname = "原本的"
    db.flush()

    req = _Req(**{f"nick_{a.id}": "小甲", f"nick_{b.id}": "小甲",
                  f"nick_{c.id}": "小丙"})
    _run(people_router.nicknames_save(req, db))

    assert db.get(Employee, a.id).nickname == "原本的", "整份都不該寫進去"
    assert db.get(Employee, b.id).nickname is None
    assert db.get(Employee, c.id).nickname is None
    assert any("小甲" in t for t in req.flashes)


def test_clearing_a_nickname_works(db, three):
    from app.routers import people as people_router
    a, b, c = three
    a.nickname = "要清掉"
    db.flush()
    _run(people_router.nicknames_save(
        _Req(**{f"nick_{a.id}": "", f"nick_{b.id}": "", f"nick_{c.id}": ""}), db))
    assert db.get(Employee, a.id).nickname is None


def test_blank_nicknames_do_not_count_as_a_clash(db, three):
    """大家都沒填的時候不能誤判成撞名。"""
    from app.routers import people as people_router
    req = _Req(**{f"nick_{e.id}": "" for e in three})
    _run(people_router.nicknames_save(req, db))
    assert not any("暱稱" in t and "已經有人" in t for t in req.flashes)
