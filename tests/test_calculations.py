# -*- coding: utf-8 -*-
"""核心計算驗證。

比對基準有兩種：
  1. 原 Excel 已算好的實際數字（加班費、投保薪資級距）
  2. 勞保局／健保署／勞動部公告的算式
執行： .venv/bin/python -m pytest tests -q
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Employee, RateSet
from app.services.attendance import (auto_break_minutes, break_overrun,  # noqa: E501
                                     punched_break_minutes,
                                     calc_overtime_pay, ceil2,
                                     split_shift_minutes)
from app.services.insurance import (bracket_amount, calc_health, calc_labor,
                                    calc_pension, covered_days, r0)
from app.services.leave import annual_leave_days, minutes_of


@pytest.fixture(scope="module")
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture(scope="module")
def rates(db):
    rs = db.scalars(select(RateSet).where(RateSet.year == 115)).first()
    assert rs is not None, "請先執行 python -m app.seed"
    return rs


def make_emp(**kw) -> Employee:
    base = dict(code="TEST", name="測試", employment_type="計時",
                hourly_rate=Decimal(206), hours_per_day=8, days_per_week=5,
                insured_on=dt.date(2024, 1, 1), health_insured_on=dt.date(2024, 1, 1),
                hired_on=dt.date(2024, 1, 1), health_role="B.員工",
                labor_insured=True, employment_insured=True,
                occupational_insured=True, pension_enrolled=True)
    base.update(kw)
    e = Employee(**base)
    e.dependants = []
    return e


# ═══════════════════════════════════════════════════════════════════
#  約定薪資
# ═══════════════════════════════════════════════════════════════════

def test_agreed_salary_parttime():
    """計時：時薪 × 每日時數 × 每周天數 × 4 + 各項津貼（Excel Q 欄）。"""
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=8, days_per_week=5,
                 supervisor_allowance=Decimal(3000))
    assert e.agreed_salary == Decimal(35960)      # 206*8*5*4 + 3000

    e2 = make_emp(hourly_rate=Decimal(201), hours_per_day=6, days_per_week=4)
    assert e2.agreed_salary == Decimal(19296)     # 合成案例：201 × 6 × 4 × 4

    e3 = make_emp(hourly_rate=Decimal(196), hours_per_day=3, days_per_week=4.5)
    assert e3.agreed_salary == Decimal("10584")


def test_agreed_salary_fulltime():
    """正職：底薪 + 全勤 + 加班津貼 + 主管加給（Excel P 欄）。"""
    e = make_emp(employment_type="正職", base_monthly=Decimal(28500),
                 attendance_allowance=Decimal(1500),
                 overtime_allowance=Decimal(1500))
    assert e.agreed_salary == Decimal(31500)
    assert e.daily_wage == Decimal(1000)          # (31500-1500)/30
    assert e.effective_hourly == Decimal(125)     # 1000/8


# ═══════════════════════════════════════════════════════════════════
#  級距查表
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("salary,expected", [
    (19296, 20008),    # 合成案例：約定薪資 19,296 → 勞保投保薪資 20,008
    (29500, 29500),
    (10584, 11100),    # 低於最低級距 → 取第一級
    (35960, 36300),
    (99999, 45800),    # 超過上限 → 勞保投保薪資上限 45,800
])
def test_labor_bracket(db, rates, salary, expected):
    assert bracket_amount(db, rates.id, "labor", salary) == expected


@pytest.mark.parametrize("salary,expected", [
    (19296, 29500),    # 健保最低投保金額
    (31500, 31800),
    (35960, 36300),
])
def test_health_bracket(db, rates, salary, expected):
    assert bracket_amount(db, rates.id, "health", salary) == expected


@pytest.mark.parametrize("salary,expected", [
    (19296, 20008),
    (10584, 11100),
    (200000, 150000),  # 勞退月提繳工資上限
])
def test_pension_bracket(db, rates, salary, expected):
    assert bracket_amount(db, rates.id, "pension", salary) == expected


def test_occupational_bracket(db, rates):
    assert bracket_amount(db, rates.id, "occupational", 19296) == 29500
    assert bracket_amount(db, rates.id, "occupational", 999999) == 72800


# ═══════════════════════════════════════════════════════════════════
#  投保天數
# ═══════════════════════════════════════════════════════════════════

def test_covered_days_full_month():
    assert covered_days(2026, 7, dt.date(2024, 1, 1), None) == 30


def test_covered_days_31_day_month_still_30():
    """月底一律視為 30 日，7/31 退保不會變成 31 天。"""
    assert covered_days(2026, 7, dt.date(2024, 1, 1), dt.date(2026, 7, 31)) == 30


def test_covered_days_mid_month_join():
    assert covered_days(2026, 7, dt.date(2026, 7, 11), None) == 20   # 11~30


def test_covered_days_mid_month_leave():
    assert covered_days(2026, 7, dt.date(2024, 1, 1), dt.date(2026, 7, 5)) == 5


def test_covered_days_join_and_leave_same_month():
    """加保 7/10、退保 7/20（含當日）→ 11 天。原 Excel 這格少算 1 天。"""
    assert covered_days(2026, 7, dt.date(2026, 7, 10), dt.date(2026, 7, 20)) == 11


def test_covered_days_february():
    """2 月未退保仍算 30 天；2/28 退保算 28 天（原表註記的行為）。"""
    assert covered_days(2026, 2, dt.date(2024, 1, 1), None) == 30
    assert covered_days(2026, 2, dt.date(2024, 1, 1), dt.date(2026, 2, 28)) == 28


def test_covered_days_outside_period():
    assert covered_days(2026, 7, dt.date(2026, 8, 1), None) == 0
    assert covered_days(2026, 7, dt.date(2024, 1, 1), dt.date(2026, 6, 30)) == 0


# ═══════════════════════════════════════════════════════════════════
#  勞保
# ═══════════════════════════════════════════════════════════════════

def test_labor_fee_full_month(db, rates):
    """投保薪資 20,008、整月、適用就保。

    員工 = ROUND(20008×11.5%×20%) + ROUND(20008×1%×20%) = 460 + 40 = 500
    公司 = ROUND(20008×11.5%×70%) + ROUND(20008×1%×70%) = 1611 + 140 = 1751
    """
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4)
    res = calc_labor(db, rates, e, 2026, 7)
    assert res.insured_salary == 20008
    assert res.days == 30
    assert res.employee_fee == Decimal(500)
    assert res.employer_fee == Decimal(1751)
    assert res.occupational_fee == r0(Decimal(29500) * Decimal("0.0019"))  # 56


def test_labor_fee_without_employment_insurance(db, rates):
    """雇主、合夥人不適用就業保險，只收普通事故那一段。"""
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4,
                 employment_insured=False)
    res = calc_labor(db, rates, e, 2026, 7)
    assert res.employee_fee == Decimal(460)
    assert res.employer_fee == Decimal(1611)
    assert res.note == "不適用就業保險"


def test_labor_fee_prorated(db, rates):
    """月中加保按日計費。"""
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4,
                 insured_on=dt.date(2026, 7, 16))
    res = calc_labor(db, rates, e, 2026, 7)
    assert res.days == 15
    assert res.employee_fee == r0(Decimal(20008) * Decimal("0.115")
                                  * Decimal("0.2") * Decimal(15) / 30) \
        + r0(Decimal(20008) * Decimal("0.01") * Decimal("0.2") * Decimal(15) / 30)


def test_labor_not_insured(db, rates):
    e = make_emp(labor_insured=False)
    res = calc_labor(db, rates, e, 2026, 7)
    assert res.employee_fee == 0 and "未在本公司投保" in res.note


# ═══════════════════════════════════════════════════════════════════
#  健保
# ═══════════════════════════════════════════════════════════════════

def test_health_employee(db, rates):
    """投保金額 29,500：員工 ROUND(29500×5.17%×30%)=458、
    公司 ROUND(29500×5.17%×60%×1.56)=1428。"""
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4)
    res = calc_health(db, rates, e, 2026, 7)
    assert res.insured_salary == 29500
    assert res.employee_fee == Decimal(458)
    assert res.employer_fee == Decimal(1428)
    assert res.supplement_base == 29500


def test_health_owner_pays_full(db, rates):
    """投保單位負責人自付全額：ROUND(29500×5.17%)=1525。"""
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4,
                 health_role="A.雇主")
    res = calc_health(db, rates, e, 2026, 7)
    assert res.employee_fee == Decimal(1525)
    assert res.supplement_base == 0     # 非「員工」身分不列二代健保薪資


def test_health_with_dependants(db, rates):
    """眷屬每人一份，第 4 位（含）以上免收。"""
    from app.models import Dependant
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4)
    e.dependants = [Dependant(name=f"眷{i}", insured_on=dt.date(2024, 1, 1))
                    for i in range(1, 6)]
    res = calc_health(db, rates, e, 2026, 7)
    # 本人 + 3 位計費眷屬 = 4 份
    assert res.employee_fee == Decimal(458) * 4
    assert res.employer_fee == Decimal(1428)          # 公司負擔不隨眷屬增加
    assert len(res.rows) == 6
    assert res.rows[-1].billable is False


def test_health_mid_month_resign_free(db, rates):
    """當月中途轉出，健保當月不收費。"""
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4,
                 health_uninsured_on=dt.date(2026, 7, 15))
    res = calc_health(db, rates, e, 2026, 7)
    assert res.mid_month_resign is True
    assert res.employee_fee == 0 and res.employer_fee == 0


def test_health_resign_on_last_day_still_charged(db, rates):
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4,
                 health_uninsured_on=dt.date(2026, 7, 31))
    res = calc_health(db, rates, e, 2026, 7)
    assert res.mid_month_resign is False
    assert res.employee_fee == Decimal(458)


# ═══════════════════════════════════════════════════════════════════
#  勞退
# ═══════════════════════════════════════════════════════════════════

def test_pension_employer_6pct(db, rates):
    """20,008 / 30 × 30 × 6% = 1200.48 → 1200。"""
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4)
    res = calc_pension(db, rates, e, 2026, 7)
    assert res.pension_salary == 20008
    assert res.employer_fee == Decimal(1200)
    assert res.employee_fee == Decimal(0)


@pytest.mark.parametrize("rate,expected", [
    (0.01, 200), (0.02, 400), (0.03, 600),
    (0.04, 800), (0.05, 1000), (0.06, 1200),
])
def test_pension_self_contribution_1_to_6(db, rates, rate, expected):
    """自提 1~6% 都要能算 —— 原 Excel 是寫死 6%。"""
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4,
                 pension_self_rate=rate)
    res = calc_pension(db, rates, e, 2026, 7)
    assert res.employee_fee == Decimal(expected)


def test_pension_owner_cannot_be_enrolled(db, rates):
    """雇主本人公司不得提繳，但可以自提。"""
    e = make_emp(hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4,
                 pension_enrolled=False, pension_self_rate=0.06)
    res = calc_pension(db, rates, e, 2026, 7)
    assert res.employer_fee == Decimal(0)
    assert res.employee_fee == Decimal(1200)
    assert "不得提繳" in res.note


# ═══════════════════════════════════════════════════════════════════
#  加班費（比對原 Excel『產假薪資計算』已算好的數字）
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("ot_hours,expected", [
    (2.25, 598),    # 193×2×1.34 + 193×0.25×1.67 = 597.82 → 598
    (2.50, 679),
    (2.42, 653),
    (3.32, 943),
    (0.42, 109),
    (1.45, 375),
    (3.15, 888),
])
def test_weekday_overtime_matches_excel(ot_hours, expected):
    bd = calc_overtime_pay("平日", ot_hours, Decimal(193), is_fulltime=False)
    assert int(bd.total) == expected


def test_restday_overtime_matches_excel():
    """休息日 6.32 小時：2h×1.34 + 4.32h×1.67 = 1909.62 → 1910。"""
    bd = calc_overtime_pay("休息日", 6.32, Decimal(193), is_fulltime=False)
    assert int(bd.total) == 1910


def test_restday_over_8_hours():
    """休息日超過 8 小時的部分按 2.67 倍。"""
    bd = calc_overtime_pay("休息日", 10, Decimal(200), is_fulltime=False)
    expected = -(-(200 * 2 * 1.34 + 200 * 6 * 1.67 + 200 * 2 * 2.67) // 1)
    assert int(bd.total) == int(expected)


def test_restday_boundary_exactly_2_hours():
    bd = calc_overtime_pay("休息日", 2, Decimal(200), is_fulltime=False)
    assert int(bd.total) == 536      # 200×2×1.34


def test_holiday_overtime_fulltime_vs_parttime():
    """國定假日：正職再加發 1 倍、計時 2 倍；前 8 小時免稅。"""
    ft = calc_overtime_pay("國定假日", 8, Decimal(200), is_fulltime=True)
    pt = calc_overtime_pay("國定假日", 8, Decimal(200), is_fulltime=False)
    assert int(ft.total) == 1600 and int(ft.holiday_within_8) == 1600
    assert int(pt.total) == 3200 and int(pt.holiday_within_8) == 3200


def test_holiday_over_8_hours_split():
    """國定假日 11 小時（計時）：前 8h ×2 免稅；後 2h ×1.34 + 1h ×1.67 應稅。"""
    bd = calc_overtime_pay("國定假日", 11, Decimal(200), is_fulltime=False)
    assert int(bd.holiday_within_8) == 3200
    assert int(bd.total) == 3200 + int(-(-(200 * 2 * 1.34 + 200 * 1 * 1.67) // 1))


def test_sunday_double_rate():
    bd = calc_overtime_pay("例假日", 5, Decimal(206), is_fulltime=False)
    assert int(bd.total) == 2060      # 206×5×2


def test_typhoon_and_closed_days_are_paid_like_a_normal_day():
    """停班日只要有人打卡進來就照平日給薪，超過 8 小時一樣算延長工時。

    2026-08-20 修正：原本停班日一律 0 小時、0 元，有出勤也拿不到錢。
    """
    # 8 小時內沒有加班費（那 8 小時走正常時薪，不在這個函式裡）
    assert calc_overtime_pay("颱風假", 0, Decimal(206), False).total == 0
    # 超過 8 小時的部分照平日倍率：2h×1.34 + 1h×1.67
    assert calc_overtime_pay("颱風假", 3, Decimal(206), False).total \
        == calc_overtime_pay("平日", 3, Decimal(206), False).total > 0
    assert calc_overtime_pay("店休", 3, Decimal(206), False).total \
        == calc_overtime_pay("平日", 3, Decimal(206), False).total


# ═══════════════════════════════════════════════════════════════════
#  時數 / 休息
# ═══════════════════════════════════════════════════════════════════

def test_break_is_always_a_whole_30_minutes():
    """休息一律扣 30 分鐘整，每工作滿 4 小時給一次。"""
    assert auto_break_minutes(0) == 0
    assert auto_break_minutes(4 * 60) == 0          # 做滿 4 小時就下班，不休息
    assert auto_break_minutes(4 * 60 + 1) == 30     # 一超過就是整整 30 分
    assert auto_break_minutes(4 * 60 + 22) == 30    # 不是 22 分
    assert auto_break_minutes(8 * 60 + 30) == 30    # 在店 8.5 小時只休一次
    assert auto_break_minutes(8 * 60 + 31) == 60    # 再超過就第二次
    assert auto_break_minutes(10 * 60) == 60        # 在店 10 小時 → 休息 1 小時
    assert auto_break_minutes(13 * 60) == 60
    assert auto_break_minutes(13 * 60 + 1) == 90


def test_punched_break_rounds_up_to_whole_30_minute_blocks():
    """2026-08-21 起：有打休息卡就照空檔算，無條件進位到 30 分的整數倍。

    比「依在店時間推算」準 —— 在店 10 小時但只休息 5 分鐘的人，
    推算會扣 60 分，照打卡只扣 30 分。

    2026-08-29 起：**一次休息最多只算 30 分**，超過的部分是「休息超時」，
    不會再多扣一段。以前 31 分鐘的休息會被扣 60 分，等於同樣在店 7.5
    小時，打了休息卡的人比沒打的（扣 30）還吃虧。
    """
    for gap in (1, 20, 25, 29, 30):
        assert punched_break_minutes([gap]) == 30
    for gap in (31, 34, 45, 59, 60):
        assert punched_break_minutes([gap]) == 30, "超過 30 分的部分只記超時"
        assert break_overrun([gap]) == gap - 30
    assert punched_break_minutes([]) == 0
    assert punched_break_minutes([0]) == 0
    # 一天休息兩次要先加總再進位
    assert punched_break_minutes([20, 25]) == 60      # 合計 45
    assert punched_break_minutes([10, 15]) == 30      # 合計 25
    # 每一次都先砍到 30 分上限，再加總進位
    assert punched_break_minutes([45, 40]) == 60      # 30 + 30
    assert break_overrun([45, 40]) == 15 + 10
    # 超過 60 分的空檔是兩頭班，不算休息
    assert punched_break_minutes([175]) == 0
    assert punched_break_minutes([175, 20]) == 30

    for gap in (20, 25, 26, 29, 30):
        assert break_overrun([gap]) == 0, "沒超過 30 分就不算超時"


def test_break_overrun_counts_as_late():
    """14:31 打休息就要 15:01 前打回來，晚幾分算幾分。"""
    assert break_overrun([34]) == 4
    assert break_overrun([45]) == 15
    assert break_overrun([30, 35]) == 5      # 只有第二次超時
    assert break_overrun([26, 20]) == 0


def test_long_gap_is_split_shift_not_a_late_break():
    """兩頭班：中間 175 分鐘的空檔不計薪，但不能算他休息超時 145 分鐘。"""
    assert split_shift_minutes([175]) == 175
    assert break_overrun([175]) == 0
    assert split_shift_minutes([175, 33]) == 175
    assert break_overrun([175, 33]) == 3


def test_actual_hours_rounds_up_to_2dp():
    """510 分鐘 − 30 分休息 = 480 分 = 8.00 小時。"""
    assert ceil2(480 / 60) == 8.0
    assert ceil2(409 / 60) == 6.82


# ═══════════════════════════════════════════════════════════════════
#  請假 / 特休
# ═══════════════════════════════════════════════════════════════════

def test_leave_minutes():
    assert minutes_of(dt.time(9, 0), dt.time(17, 30), break_minutes=30) == 480
    assert minutes_of(dt.time(9, 30), dt.time(10, 5)) == 35
    assert minutes_of(None, None, full_day=True, day_hours=6) == 360


@pytest.mark.parametrize("years,days", [
    (0.4, 0), (0.5, 3), (1, 7), (2, 10), (3, 14), (4, 14),
    (5, 15), (9, 15), (10, 16), (15, 21), (24, 30),
])
def test_annual_leave_table(years, days):
    """勞基法 §38 特別休假日數。"""
    assert annual_leave_days(years)[0] == days


# ═══════════════════════════════════════════════════════════════════
#  四捨五入
# ═══════════════════════════════════════════════════════════════════

def test_r0_is_half_up_not_bankers():
    """Python 內建 round(2.5)=2（銀行家捨入），保費必須用 half-up。"""
    assert r0(Decimal("2.5")) == 3
    assert r0(Decimal("0.5")) == 1
    assert r0(Decimal("457.545")) == 458
