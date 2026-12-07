# -*- coding: utf-8 -*-
"""排班取整、遲到累計，以及第二輪需求的保險規則。"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AttendanceDay, Dependant, Employee, RateSet
from app.services.attendance import (recalc_day, resolve_times,
                                     round_to_boundary)
from app.services.insurance import (bracket_amount, calc_health, calc_labor,
                                    calc_pension, covered_days, minimum_bracket)


@pytest.fixture(scope="module")
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture(scope="module")
def rates(db):
    return db.scalars(select(RateSet).where(RateSet.year == 115)).first()


def emp(**kw) -> Employee:
    base = dict(code="T", name="測試", employment_type="計時",
                hourly_rate=Decimal(206), hours_per_day=8, days_per_week=5,
                insured_on=dt.date(2024, 1, 1), health_insured_on=dt.date(2024, 1, 1),
                hired_on=dt.date(2024, 1, 1), health_role="B.員工",
                labor_insured=True, employment_insured=True,
                occupational_insured=True, pension_enrolled=True,
                health_no_self_pay=False, use_minimum_bracket=False,
                pension_insured_on=None, pension_uninsured_on=None,
                labor_salary_override=None, occupational_salary_override=None,
                health_salary_override=None, pension_salary_override=None,
                pension_self_rate=0.0)
    base.update(kw)
    e = Employee(**base)
    e.dependants = []
    return e


T = dt.time


# ═══════════════════════════════════════════════════════════════════
#  ① 打卡取整到整點／半點
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("punch,expected", [
    # 2026-08-20 起以 15 分鐘為一格：整點、15、30、45 分
    ("09:40", "09:45"),   # 主管舉的例子：9:40 打卡 → 9:45 的班
    ("09:50", "09:45"),
    ("09:52", "09:45"),   # 離 9:45 比較近
    ("09:53", "10:00"),   # 離 10:00 比較近
    ("10:00", "10:00"),
    ("10:01", "10:00"),   # 遲到 1 分，班別仍是 10:00
    ("10:07", "10:00"),
    ("10:08", "10:15"),
    ("13:29", "13:30"),
    ("23:55", "00:00"),   # 跨日邊界不會爆掉
])
def test_round_to_boundary(punch, expected):
    h, m = map(int, punch.split(":"))
    eh, em = map(int, expected.split(":"))
    assert round_to_boundary(T(h, m)) == T(eh, em)


def test_early_punch_does_not_earn_time():
    """10 點的班 9:50 打卡，一律從 10:00 起算，不多給 10 分鐘。"""
    r = resolve_times(T(9, 50), T(18, 30), T(10, 0), T(18, 30), "排班表")
    assert r.effective_in == T(10, 0)
    assert r.late_minutes == 0


def test_late_punch_does_not_reduce_paid_hours():
    """10:01 打卡：記遲到 1 分，但計薪仍從 10:00 起算。

    遲到只由每月門檻扣一次，不在當天的時數上再扣一次。
    """
    r = resolve_times(T(10, 1), T(18, 30), T(10, 0), T(18, 30), "排班表")
    assert r.effective_in == T(10, 0)
    assert r.late_minutes == 1


@pytest.mark.parametrize("punch,late", [
    ("10:00", 0), ("10:01", 1), ("10:15", 15), ("10:30", 30), ("11:05", 65),
])
def test_late_minutes_with_schedule(punch, late):
    h, m = map(int, punch.split(":"))
    r = resolve_times(T(h, m), T(18, 30), T(10, 0), T(18, 30), "排班表")
    assert r.late_minutes == late


def test_infer_shift_when_no_schedule():
    """沒有排班時推定班別，來源標記為『推定』。"""
    r = resolve_times(T(9, 40), T(18, 30))
    assert r.shift_in == T(9, 45)          # 15 分鐘制：9:40 → 9:45 的班
    assert r.source == "推定"
    assert r.effective_in == T(9, 45)
    assert r.late_minutes == 0


def test_early_leave_recorded():
    r = resolve_times(T(10, 0), T(18, 0), T(10, 0), T(18, 30), "排班表")
    assert r.early_leave_minutes == 30
    assert r.effective_out == T(18, 0)


def test_overnight_shift():
    """跨午夜的班別不會算成負數。"""
    r = resolve_times(T(22, 0), T(2, 0), T(22, 0), T(2, 0), "排班表")
    assert r.late_minutes == 0
    assert r.effective_in == T(22, 0)


# ═══════════════════════════════════════════════════════════════════
#  ② 取整對工時與加班的影響
# ═══════════════════════════════════════════════════════════════════

def _day(punch_in, punch_out, shift_in=None, shift_out=None, day_type="平日"):
    d = AttendanceDay(period_id=1, employee_id=1, work_date=dt.date(2026, 7, 1),
                      day_type=day_type, punch_in=punch_in, punch_out=punch_out,
                      shift_in=shift_in, shift_out=shift_out,
                      break_minutes=0, manual=False)
    return d


def test_early_punch_does_not_create_overtime():
    """排班 10:00-18:30（含 30 分休息＝8 小時）。
    9:50 打卡不該因為早到 10 分鐘就產生加班。"""
    e = emp()
    d = _day(T(9, 50), T(18, 30), T(10, 0), T(18, 30))
    recalc_day(d, e, gaps=[])
    assert d.actual_hours == 8.0
    assert d.ot_hours == 0.0
    assert d.ot_pay == 0


def test_real_overtime_still_captured():
    """同一個班待到 20:30（在店 10.5 小時）→ 超過 8 小時的部分算加班。

    在店 10.5 小時會有兩次休息共 60 分，實際工時 9.5 小時
    —— 對應主管講的「上了 10 個小時，中間就會有 1 小時休息時間」。
    """
    e = emp()
    d = _day(T(10, 0), T(20, 30), T(10, 0), T(18, 30))
    recalc_day(d, e, gaps=[])
    assert d.break_minutes == 60
    assert d.actual_hours == 9.5
    assert d.ot_hours == 1.5
    assert d.ot_pay > 0


def test_late_does_not_reduce_hours():
    """遲到 30 分，當天時數不變 —— 遲到只由每月門檻扣一次。

    以前是「晚到多久就少算多久」，結果變成罰兩次，而且門檻內的
    小遲到也照樣扣到錢。
    """
    e = emp()
    d = _day(T(10, 30), T(18, 30), T(10, 0), T(18, 30))
    recalc_day(d, e, gaps=[])
    assert d.late_minutes == 30
    assert d.actual_hours == 8.0


# ═══════════════════════════════════════════════════════════════════
#  ③ 健保：65 歲以上免自付額
# ═══════════════════════════════════════════════════════════════════

def test_health_no_self_pay_waives_employee_portion(db, rates):
    e = emp(health_no_self_pay=True, health_no_self_pay_reason="滿65歲，桃園市政府補助")
    res = calc_health(db, rates, e, 2026, 7)
    assert res.employee_fee == 0
    assert res.self_pay_waived is True
    assert res.employer_fee > 0, "公司負擔不受免自付額影響"


def test_health_no_self_pay_also_waives_dependants(db, rates):
    e = emp(health_no_self_pay=True)
    e.dependants = [Dependant(name="眷屬甲", insured_on=dt.date(2024, 1, 1))]
    res = calc_health(db, rates, e, 2026, 7)
    assert res.employee_fee == 0


# ═══════════════════════════════════════════════════════════════════
#  ④ 沒有勞保也能自提勞退
# ═══════════════════════════════════════════════════════════════════

def test_pension_self_contribution_without_labor_insurance(db, rates):
    """沒投勞保（沒有加保日），但有填勞退提繳起始日 → 自提照算。"""
    e = emp(labor_insured=False, insured_on=None, pension_enrolled=False,
            pension_self_rate=0.06, pension_insured_on=dt.date(2024, 1, 1))
    labor = calc_labor(db, rates, e, 2026, 7)
    assert labor.employee_fee == 0, "本來就沒有勞保"

    res = calc_pension(db, rates, e, 2026, 7, labor.days)
    assert res.days == 30
    assert res.employee_fee > 0, "沒勞保也要能自提勞退"
    assert res.employer_fee == 0


def test_pension_uses_own_dates(db, rates):
    """勞退起訖日與勞保不同時，天數以勞退自己的日期為準。"""
    e = emp(insured_on=dt.date(2024, 1, 1),
            pension_insured_on=dt.date(2026, 7, 16),
            pension_self_rate=0.06)
    labor = calc_labor(db, rates, e, 2026, 7)
    res = calc_pension(db, rates, e, 2026, 7, labor.days)
    assert labor.days == 30
    assert res.days == 15, "勞退應該用自己的提繳起始日"


def test_pension_falls_back_to_labor_dates(db, rates):
    e = emp(insured_on=dt.date(2026, 7, 11), pension_self_rate=0.06)
    labor = calc_labor(db, rates, e, 2026, 7)
    res = calc_pension(db, rates, e, 2026, 7, labor.days)
    assert res.days == labor.days == 20


# ═══════════════════════════════════════════════════════════════════
#  ⑤ 雇主：公司不繳健保
# ═══════════════════════════════════════════════════════════════════

def test_owner_health_employer_pays_nothing(db, rates):
    e = emp(health_role="A.雇主")
    res = calc_health(db, rates, e, 2026, 7)
    assert res.employer_fee == 0, "雇主的健保公司不負擔"
    assert res.employee_fee > 0, "雇主自付全額"


def test_employee_health_employer_still_pays(db, rates):
    e = emp(health_role="B.員工")
    res = calc_health(db, rates, e, 2026, 7)
    assert res.employer_fee > 0


# ═══════════════════════════════════════════════════════════════════
#  ⑥ 計時人員自動抓最低級距
# ═══════════════════════════════════════════════════════════════════

def test_minimum_brackets_differ_per_scheme(db, rates):
    """四張表的最低級距不一樣，不能共用一個數字。"""
    assert minimum_bracket(db, rates.id, "labor").amount == 11100
    assert minimum_bracket(db, rates.id, "occupational").amount == 29500
    assert minimum_bracket(db, rates.id, "health").amount == 29500
    assert minimum_bracket(db, rates.id, "pension").amount == 1500


def test_use_minimum_bracket(db, rates):
    """約定薪資 35,960 的計時人員，勾選後各險種都走自己的最低級距。"""
    e = emp(use_minimum_bracket=True)          # 206×8×5×4 = 32,960
    labor = calc_labor(db, rates, e, 2026, 7)
    health = calc_health(db, rates, e, 2026, 7)
    pension = calc_pension(db, rates, e, 2026, 7, labor.days)
    assert labor.insured_salary == 11100
    assert labor.occupational_salary == 29500
    assert health.insured_salary == 29500
    # 勞退跟著勞保申報的級距走（11,100），不是勞退表的第一級 1,500
    assert pension.pension_salary == 11100


def test_without_flag_follows_wage(db, rates):
    e = emp(use_minimum_bracket=False)
    labor = calc_labor(db, rates, e, 2026, 7)
    assert labor.insured_salary == bracket_amount(db, rates.id, "labor",
                                                  e.agreed_salary)
    assert labor.insured_salary > 11100


# ═══════════════════════════════════════════════════════════════════
#  ⑦ 勞保與職保的手動指定要分開
# ═══════════════════════════════════════════════════════════════════

def test_labor_and_occupational_overrides_are_independent(db, rates):
    e = emp(labor_salary_override=20008, occupational_salary_override=29500)
    res = calc_labor(db, rates, e, 2026, 7)
    assert res.insured_salary == 20008
    assert res.occupational_salary == 29500


def test_labor_override_does_not_leak_into_occupational(db, rates):
    """只指定勞保時，職保仍依自己的級距表查 —— 這是原本的 bug。

    約定薪資 32,960 對應職保第 4 級 33,300；若沿用勞保的手動指定值，
    會錯誤地變成 11,100（那還低於職保最低級距 29,500）。
    """
    e = emp(labor_salary_override=11100)
    res = calc_labor(db, rates, e, 2026, 7)
    assert res.insured_salary == 11100
    assert res.occupational_salary != 11100, "職保不該跟著勞保的手動指定值走"
    assert res.occupational_salary == bracket_amount(
        db, rates.id, "occupational", e.agreed_salary) == 33300


# ═══════════════════════════════════════════════════════════════════
#  ⑧ 離職：健保整月制、勞保職保按日
# ═══════════════════════════════════════════════════════════════════

def test_resign_mid_month_health_free_labor_prorated(db, rates):
    """7/25 離職：健保當月不收，勞保職保算到 7/25 共 25 天。"""
    e = emp(uninsured_on=dt.date(2026, 7, 25),
            health_uninsured_on=dt.date(2026, 7, 25))
    labor = calc_labor(db, rates, e, 2026, 7)
    health = calc_health(db, rates, e, 2026, 7)

    assert labor.days == 25
    assert labor.employee_fee > 0
    assert labor.occupational_fee > 0

    assert health.mid_month_resign is True
    assert health.employee_fee == 0
    assert health.employer_fee == 0


def test_resign_on_month_end_health_still_charged(db, rates):
    """做到月底才離職，健保照收整月。"""
    e = emp(uninsured_on=dt.date(2026, 7, 31),
            health_uninsured_on=dt.date(2026, 7, 31))
    labor = calc_labor(db, rates, e, 2026, 7)
    health = calc_health(db, rates, e, 2026, 7)
    assert labor.days == 30
    assert health.employee_fee > 0


def test_join_mid_month_health_charged_full(db, rates):
    """月中到職：健保收整月，勞保按日。"""
    e = emp(insured_on=dt.date(2026, 7, 16),
            health_insured_on=dt.date(2026, 7, 16))
    labor = calc_labor(db, rates, e, 2026, 7)
    health = calc_health(db, rates, e, 2026, 7)
    assert labor.days == 15
    assert health.employee_fee > 0, "健保以月為單位，加保當月即收整月"
    assert covered_days(2026, 7, dt.date(2026, 7, 16), None) == 15
