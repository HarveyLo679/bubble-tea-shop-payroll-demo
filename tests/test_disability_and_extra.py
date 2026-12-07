# -*- coding: utf-8 -*-
"""輕度身心障礙保費補助，以及主管手動加給的分鐘數。"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AttendanceDay, Employee, PayPeriod, RateSet
from app.services import attendance as att
from app.services.insurance import MILD_DISABILITY_SUBSIDY, calc_health, calc_labor


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def rates(db):
    return db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()


def _emp(db, code, **kw):
    kw.setdefault("employment_type", "正職")
    kw.setdefault("base_monthly", Decimal(30000))   # agreed_salary 由這裡推出來
    kw.setdefault("hours_per_day", 8)
    kw.setdefault("days_per_week", 5)
    kw.setdefault("hired_on", dt.date(2025, 1, 1))
    kw.setdefault("insured_on", dt.date(2025, 1, 1))
    kw.setdefault("health_insured_on", dt.date(2025, 1, 1))
    e = Employee(code=code, name=f"測試{code}", **kw)
    db.add(e)
    db.flush()
    return e


# ═══════════════════════════════════════════════════════════════════
#  輕度身心障礙：政府補助自付保費 1/4
# ═══════════════════════════════════════════════════════════════════

def test_mild_disability_cuts_a_quarter_of_the_labor_self_pay(db, rates):
    """《身心障礙者參加社會保險保險費補助辦法》§5：輕度補助自付部分 1/4。"""
    plain = _emp(db, "MD01")
    mild = _emp(db, "MD02", mild_disability=True)

    a = calc_labor(db, rates, plain, 2026, 7)
    b = calc_labor(db, rates, mild, 2026, 7)

    assert a.subsidy == 0
    assert b.subsidy > 0
    assert b.employee_fee == a.employee_fee - b.subsidy
    # 大約就是 1/4，但因為分項各自四捨五入，不會剛好等於總額的 1/4
    assert abs(b.subsidy - a.employee_fee * MILD_DISABILITY_SUBSIDY) <= 1


def test_subsidy_is_rounded_per_premium_item_not_on_the_total(db, rates):
    """勞保局：「各分項保險費均計至元，角以下四捨五入」。

    2026-08-20 對繳款單抓到的差異 —— 投保薪資 11,100、投保天數 2 天：
        普通事故 17.02 → 17，補助 r0(17×25%) = 4  → 自付 13
        就業保險  1.48 →  1，補助 r0( 1×25%) = 0  → 自付  1
        自付合計 14                                    ← 與繳款單相符
    先加總再補助會算成 r0(18×25%) = r0(4.5) = 5 → 自付 13，少收 1 元。
    """
    e = _emp(db, "MD14", mild_disability=True,
             labor_salary_override=11100,
             insured_on=dt.date(2026, 7, 29))       # 7/29 加保 → 30 天制算 2 天
    res = calc_labor(db, rates, e, 2026, 7)

    assert res.days == 2
    assert res.insured_salary == 11100
    assert res.employee_fee == 14
    assert res.subsidy == 4
    assert res.employer_fee == 65        # 60 + 5，補助不影響公司負擔


def test_mild_disability_never_touches_what_the_company_pays(db, rates):
    """補助的是「被保險人自付」那一份，公司負擔一毛都沒少。

    這條特別立一個測試，是因為很容易被誤會成「請身障員工公司比較省」。
    """
    plain = _emp(db, "MD03")
    mild = _emp(db, "MD04", mild_disability=True)

    a, b = (calc_labor(db, rates, e, 2026, 7) for e in (plain, mild))
    assert b.employer_fee == a.employer_fee
    assert b.wage_arrears_base == a.wage_arrears_base

    ah, bh = (calc_health(db, rates, e, 2026, 7) for e in (plain, mild))
    assert bh.employer_fee == ah.employer_fee


def test_occupational_insurance_has_no_self_pay_to_subsidise(db, rates):
    """職災保險全額由公司負擔，沒有自付額，所以不在補助範圍內。"""
    plain = _emp(db, "MD05")
    mild = _emp(db, "MD06", mild_disability=True)

    a, b = (calc_labor(db, rates, e, 2026, 7) for e in (plain, mild))
    assert b.occupational_fee == a.occupational_fee
    assert b.occupational_fee > 0


def test_mild_disability_cuts_a_quarter_of_the_health_self_pay(db, rates):
    plain = _emp(db, "MD07")
    mild = _emp(db, "MD08", mild_disability=True)

    a, b = (calc_health(db, rates, e, 2026, 7) for e in (plain, mild))
    assert a.subsidy == 0
    assert b.subsidy == round(a.employee_fee * MILD_DISABILITY_SUBSIDY)
    assert b.employee_fee == a.employee_fee - b.subsidy


def test_dependants_are_not_subsidised_by_the_employees_own_status(db, rates):
    """補助是看「那個人本人」有沒有手冊，眷屬跟著自己走，不跟著員工走。"""
    from app.models import Dependant

    mild = _emp(db, "MD09", mild_disability=True)
    mild.dependants.append(Dependant(name="眷屬甲", relation="配偶",
                                     insured_on=dt.date(2025, 1, 1)))
    db.flush()

    res = calc_health(db, rates, mild, 2026, 7)
    dep = [r for r in res.rows if r.role == "C.眷屬"][0]
    own = [r for r in res.rows if r.label == "本人"][0]

    # 眷屬那一列還是原價，補助只出現在本人那一列
    assert dep.employee_fee == round(Decimal(res.insured_salary)
                                     * Decimal(str(rates.health_rate))
                                     * Decimal(str(rates.health_employee_share)))
    assert own.employee_fee < dep.employee_fee


def test_supplement_premium_is_outside_the_subsidy(db, rates):
    """二代健保補充保費不在補助範圍（健保署明文排除），二代健保薪資不受影響。"""
    plain = _emp(db, "MD10")
    mild = _emp(db, "MD11", mild_disability=True)

    a, b = (calc_health(db, rates, e, 2026, 7) for e in (plain, mild))
    assert b.supplement_base == a.supplement_base


def test_no_enrolment_means_no_subsidy(db, rates):
    """沒投保就沒有自付額，也就沒有補助可以扣。"""
    e = _emp(db, "MD12", mild_disability=True, labor_insured=False)
    res = calc_labor(db, rates, e, 2026, 7)
    assert res.employee_fee == 0
    assert res.subsidy == 0


def test_subsidy_is_retroactive_when_ticked_later(db, rates):
    """身障身分常常是次月收到繳費通知才知道，事後補勾要能追溯整個月。"""
    e = _emp(db, "MD13")
    before = calc_labor(db, rates, e, 2026, 7).employee_fee
    e.mild_disability = True
    db.flush()
    after = calc_labor(db, rates, e, 2026, 7)
    assert after.employee_fee < before
    assert after.subsidy > 0


# ═══════════════════════════════════════════════════════════════════
#  主管手動加給的分鐘數
# ═══════════════════════════════════════════════════════════════════

def _day(db, emp, **kw):
    p = PayPeriod(year=2026, month=7,
                  rate_set_id=db.scalars(select(RateSet)).first().id)
    db.add(p)
    db.flush()
    row = AttendanceDay(period_id=p.id, employee_id=emp.id,
                        work_date=dt.date(2026, 7, 6), day_type="平日", **kw)
    db.add(row)
    db.flush()
    return row


def test_extra_minutes_are_paid_by_the_minute(db):
    """收店比較晚，主管填 15 就多給 15 分鐘 —— 不受半小時單位限制。

    22:30 該收店卻忙到 22:45，下班無條件捨去會把那 15 分鐘吃掉，
    這一欄就是用來補回來的。
    """
    e = _emp(db, "EX01", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(14, 0), punch_out=dt.time(22, 45),
               shift_in=dt.time(14, 0), shift_out=dt.time(22, 30),
               shift_source="排班表")

    att.recalc_day(row, e, 30, gaps=[])
    plain = row.actual_hours          # 22:45 捨去成 22:30 → 在店 8.5h、休息 30 分

    row.extra_minutes = 15
    att.recalc_day(row, e, 30, gaps=[])
    assert row.actual_hours == pytest.approx(plain + 0.25)


def test_extra_minutes_count_towards_the_eight_hour_overtime_line(db):
    """加給的分鐘併進當天時數，所以加完超過 8 小時的部分照樣算加班。"""
    e = _emp(db, "EX02", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(14, 0), punch_out=dt.time(22, 30),
               shift_in=dt.time(14, 0), shift_out=dt.time(22, 30),
               shift_source="排班表")

    att.recalc_day(row, e, 30, gaps=[])
    assert row.actual_hours == pytest.approx(8.0)
    assert row.ot_hours == pytest.approx(0.0)

    row.extra_minutes = 15
    att.recalc_day(row, e, 30, gaps=[])
    assert row.actual_hours == pytest.approx(8.25)
    assert row.normal_hours == pytest.approx(8.0)
    assert row.ot_hours == pytest.approx(0.25)
    assert row.ot_pay > 0


def test_extra_minutes_survive_a_rebuild(db):
    """重新核算不能把主管填的加給洗掉 —— 那是他自己輸入的資料。"""
    from app.models import PunchRecord

    e = _emp(db, "EX03", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(14, 0), punch_out=dt.time(22, 30),
               shift_in=dt.time(14, 0), shift_out=dt.time(22, 30),
               shift_source="排班表")
    row.extra_minutes = 20
    p = db.get(PayPeriod, row.period_id)
    db.add(PunchRecord(period_id=p.id, employee_id=e.id,
                       employee_code=e.code, employee_name=e.name,
                       work_date=dt.date(2026, 7, 6),
                       punch_in=dt.time(14, 0), punch_out=dt.time(22, 30)))
    db.flush()

    att.rebuild_attendance(db, p)
    fresh = db.scalars(select(AttendanceDay)
                       .where(AttendanceDay.period_id == p.id)).first()
    assert fresh.extra_minutes == 20
    # 8h + 20 分 = 8.3333…，時數一律無條件進位到小數兩位 → 8.34
    assert fresh.actual_hours == pytest.approx(8.34)


def test_zero_extra_minutes_changes_nothing(db):
    e = _emp(db, "EX04", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(14, 0), punch_out=dt.time(22, 30),
               shift_in=dt.time(14, 0), shift_out=dt.time(22, 30),
               shift_source="排班表")
    att.recalc_day(row, e, 30, gaps=[])
    assert row.actual_hours == pytest.approx(8.0)


# ═══════════════════════════════════════════════════════════════════
#  颱風假／店休：有打卡就照平日給薪
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("day_type", ["颱風假", "店休"])
def test_typhoon_day_pays_normally_when_someone_actually_worked(db, day_type):
    """停班不代表沒人上班 —— 有打卡就照平日算，8 小時內正常、超過算加班。"""
    e = _emp(db, f"TY{day_type[0]}", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(10, 0), punch_out=dt.time(18, 30),
               shift_in=dt.time(10, 0), shift_out=dt.time(18, 30),
               shift_source="排班表")
    row.day_type = day_type
    att.recalc_day(row, e, 15, gaps=[])

    assert row.actual_hours == pytest.approx(8.0)
    assert row.normal_hours == pytest.approx(8.0)     # 以前是 0
    assert row.ot_hours == pytest.approx(0.0)


def test_typhoon_day_without_any_punch_is_still_zero(db):
    """沒來上班的停班日維持 0 小時，不會憑空生出薪水。"""
    e = _emp(db, "TY0", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, shift_in=dt.time(10, 0), shift_out=dt.time(18, 30),
               shift_source="排班表")
    row.day_type = "颱風假"
    att.recalc_day(row, e, 15, gaps=[])
    assert row.actual_hours == 0.0
    assert row.normal_hours == 0.0
    assert row.ot_pay == 0


def test_typhoon_overtime_uses_weekday_rates(db):
    """停班日做超過 8 小時，加班費和平日一樣（不是假日倍率）。"""
    e = _emp(db, "TY2", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(9, 0), punch_out=dt.time(20, 0),
               shift_in=dt.time(9, 0), shift_out=dt.time(20, 0),
               shift_source="排班表")
    row.day_type = "颱風假"
    att.recalc_day(row, e, 15, gaps=[])
    plain = att.calc_overtime_pay("平日", row.ot_hours, e.effective_hourly, False)
    assert row.ot_hours > 0
    assert row.ot_pay == plain.total


# ═══════════════════════════════════════════════════════════════════
#  每分鐘計薪人員（不打休息卡的老闆／主管）
# ═══════════════════════════════════════════════════════════════════

def test_per_minute_staff_start_and_end_at_the_actual_punch(db):
    """9:23 打卡就是 9:23 開始、15:03 打卡就是算到 15:03。"""
    e = _emp(db, "PM01", employment_type="計時", hourly_rate=Decimal(200),
             per_minute_pay=True)
    row = _day(db, e, punch_in=dt.time(9, 23), punch_out=dt.time(15, 3))
    att.recalc_day(row, e, 15, gaps=[])

    assert row.effective_in == dt.time(9, 23)
    assert row.effective_out == dt.time(15, 3)
    # 在店 5h40m = 340 分，滿 4.5 小時 → 扣 30 分 → 310 分 = 5.17 小時
    assert row.break_minutes == 30
    assert row.actual_hours == pytest.approx(5.17)


def test_per_minute_staff_never_get_a_late_mark(db):
    """不算遲到、不算早退 —— 這類人員沒有班表可言。"""
    e = _emp(db, "PM02", employment_type="計時", hourly_rate=Decimal(200),
             per_minute_pay=True)
    row = _day(db, e, punch_in=dt.time(11, 5), punch_out=dt.time(15, 0),
               shift_in=dt.time(10, 0), shift_out=dt.time(18, 30),
               shift_source="排班表")
    att.recalc_day(row, e, 15, gaps=[])
    assert row.late_minutes == 0
    assert row.early_leave_minutes == 0
    assert row.effective_in == dt.time(11, 5)


@pytest.mark.parametrize("out_time,in_store,break_min", [
    (dt.time(13, 52), 269, 0),     # 在店 4h29m，還不滿 4.5 小時 → 不扣
    (dt.time(13, 53), 270, 30),    # 剛好滿 4.5 小時 → 扣 30
    (dt.time(18, 23), 540, 30),    # 在店滿 9 小時 → 還是 30，不會變 60
    (dt.time(21, 23), 720, 30),    # 在店 12 小時 → 一樣 30，一天就是上限
])
def test_per_minute_break_is_capped_at_thirty_minutes(db, out_time, in_store, break_min):
    """在店滿 4.5 小時扣 30，**一天最多就是 30 分**（2026-08-21 主管確認）。

    一般人員在店滿 8.5 小時會扣到第二次（共 60 分），這些人不會 ——
    老闆、主管是隨時在顧店，不會真的離開兩次。
    """
    e = _emp(db, f"PM{out_time:%H%M}", employment_type="計時",
             hourly_rate=Decimal(200), per_minute_pay=True)
    row = _day(db, e, punch_in=dt.time(9, 23), punch_out=out_time)
    att.recalc_day(row, e, 15, gaps=[])
    assert att.minutes_between(row.effective_in, row.effective_out) == in_store
    assert row.break_minutes == break_min


def test_per_minute_staff_still_get_normal_overtime(db):
    """加班規則完全一樣：扣掉休息後超過 8 小時就算加班。"""
    e = _emp(db, "PM03", employment_type="計時", hourly_rate=Decimal(200),
             per_minute_pay=True)
    row = _day(db, e, punch_in=dt.time(9, 0), punch_out=dt.time(19, 0))
    att.recalc_day(row, e, 15, gaps=[])
    # 在店 10 小時 → 最多扣 30 分 → 9.5 小時 → 正常 8、加班 1.5
    assert row.break_minutes == 30
    assert row.actual_hours == pytest.approx(9.5)
    assert row.normal_hours == pytest.approx(8.0)
    assert row.ot_hours == pytest.approx(1.5)
    assert row.ot_pay == att.calc_overtime_pay("平日", 1.5, e.effective_hourly, False).total


def test_general_staff_are_unaffected_by_the_per_minute_flag(db):
    """沒勾的人一切照舊：從班表起算、15 分鐘捨去、遲到照記。"""
    e = _emp(db, "PM04", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(10, 1), punch_out=dt.time(18, 40),
               shift_in=dt.time(10, 0), shift_out=dt.time(18, 30),
               shift_source="排班表")
    att.recalc_day(row, e, 15, gaps=[])
    assert row.effective_in == dt.time(10, 0)      # 從班表起算
    assert row.effective_out == dt.time(18, 30)    # 18:40 捨去成 18:30
    assert row.late_minutes == 1


# ═══════════════════════════════════════════════════════════════════
#  有打休息卡 vs 沒打休息卡（2026-08-21 主管核可的 B 案）
# ═══════════════════════════════════════════════════════════════════

def test_punched_break_beats_the_in_store_estimate(db):
    """在店 10 小時但只休息 5 分鐘 → 扣 30 分，不是推算的 60 分。"""
    e = _emp(db, "BK01", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(9, 0), punch_out=dt.time(19, 0))

    att.recalc_day(row, e, 15, gaps=[5])
    assert row.break_minutes == 30
    assert row.actual_hours == pytest.approx(9.5)

    # 同一天沒打休息卡 → 回頭用在店時間推算，扣 60
    row.break_manual = False
    att.recalc_day(row, e, 15, gaps=[])
    assert row.break_minutes == 60
    assert row.actual_hours == pytest.approx(9.0)


def test_a_long_punched_break_only_costs_thirty_minutes(db):
    """打卡休息 34 分 → 只扣 30 分，另外記 4 分鐘休息超時。

    兩件事是分開的：30 分是不計薪時間，4 分併進每月遲到門檻。
    超過 30 分的那 4 分鐘不會再被當成休息多扣一段 —— 不然同樣在店
    9 小時，打了休息卡的人反而比沒打的還吃虧。
    """
    e = _emp(db, "BK02", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(10, 0), punch_out=dt.time(19, 0))
    att.recalc_day(row, e, 15, gaps=[34])
    assert row.break_minutes == 30
    assert row.break_late_minutes == 4
    assert row.actual_hours == pytest.approx(8.5)


def test_two_short_breaks_are_summed_before_rounding(db):
    """一天休息兩次先加總再進位：20 + 25 = 45 → 扣 60，不是 30 + 30。"""
    e = _emp(db, "BK03", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(9, 0), punch_out=dt.time(19, 0))
    att.recalc_day(row, e, 15, gaps=[20, 25])
    assert row.break_minutes == 60


def test_split_shift_gap_is_still_not_a_break(db):
    """超過 60 分的空檔是兩頭班：不計薪，但不換算成休息。"""
    e = _emp(db, "BK04", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(9, 0), punch_out=dt.time(19, 0))
    att.recalc_day(row, e, 15, gaps=[175, 20])
    # 175 分不在店（不計薪）＋ 20 分休息進位成 30
    assert row.break_minutes == 175 + 30
    assert row.break_late_minutes == 0        # 兩頭班不算休息超時


def test_per_minute_staff_ignore_punched_breaks(db):
    """每分鐘計薪的人依定義不打休息卡，仍走自己的在店時間門檻。"""
    e = _emp(db, "BK05", employment_type="計時", hourly_rate=Decimal(200),
             per_minute_pay=True)
    row = _day(db, e, punch_in=dt.time(9, 0), punch_out=dt.time(19, 0))
    att.recalc_day(row, e, 15, gaps=[5])
    assert row.break_minutes == 30            # 在店滿 4.5 小時 → 30，不看那 5 分鐘
    assert row.break_late_minutes == 0


# ═══════════════════════════════════════════════════════════════════
#  下午 3 點後開始上班的一般人員不扣休息
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("start,break_min", [
    (dt.time(10, 0), 30),    # 早班 → 在店 6 小時，照常扣 30
    (dt.time(14, 0), 30),    # 兩點的班 → 照常扣
    (dt.time(14, 59), 30),   # 差一分鐘 → 還是扣
    (dt.time(15, 0), 0),     # 三點整 → 不扣
    (dt.time(17, 0), 0),     # 晚班 → 不扣
])
def test_evening_shifts_have_no_break_deducted(db, start, break_min):
    """下午沒有尖峰，人員在店裡隨時能喘口氣，不另外扣休息時段。

    一律排 6 小時的班（在店 6 小時，一般規則會扣 30 分），
    這樣差別就純粹來自「幾點開始上班」。
    """
    e = _emp(db, f"EV{start:%H%M}", employment_type="計時", hourly_rate=Decimal(200))
    end = dt.time((start.hour + 6) % 24, start.minute)
    row = _day(db, e, punch_in=start, punch_out=end,
               shift_in=start, shift_out=end, shift_source="排班表")
    att.recalc_day(row, e, 15, gaps=[])
    assert row.break_minutes == break_min


def test_evening_shift_ignores_the_punch_card_break_too(db):
    """晚班連打了休息卡也不扣 —— 整段都算工作時間。"""
    e = _emp(db, "EV01", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(16, 0), punch_out=dt.time(23, 0),
               shift_in=dt.time(16, 0), shift_out=dt.time(23, 0),
               shift_source="排班表")
    att.recalc_day(row, e, 15, gaps=[25])
    assert row.break_minutes == 0
    assert row.break_late_minutes == 0        # 沒有休息時段就沒有超時可言
    assert row.actual_hours == pytest.approx(7.0)


def test_evening_split_shift_is_still_unpaid(db):
    """不扣休息不代表兩頭班也照給 —— 超過 60 分的空檔人根本不在店裡。"""
    e = _emp(db, "EV02", employment_type="計時", hourly_rate=Decimal(200))
    row = _day(db, e, punch_in=dt.time(15, 0), punch_out=dt.time(23, 0),
               shift_in=dt.time(15, 0), shift_out=dt.time(23, 0),
               shift_source="排班表")
    att.recalc_day(row, e, 15, gaps=[120])
    assert row.break_minutes == 120           # 只有兩頭班那段，沒有額外的休息
    assert row.actual_hours == pytest.approx(6.0)


def test_evening_rule_does_not_touch_per_minute_staff(db):
    """每分鐘計薪的人不受這條影響，照樣滿 4.5 小時扣 30。"""
    e = _emp(db, "EV03", employment_type="計時", hourly_rate=Decimal(200),
             per_minute_pay=True)
    row = _day(db, e, punch_in=dt.time(16, 0), punch_out=dt.time(23, 0))
    att.recalc_day(row, e, 15, gaps=[])
    assert row.break_minutes == 30


# ═══════════════════════════════════════════════════════════════════
#  積欠工資墊償基金：先加總再乘，只進位一次
# ═══════════════════════════════════════════════════════════════════

def test_wage_arrears_rounds_once_on_the_unit_total(rates):
    """《積欠工資墊償基金提繳及墊償管理辦法》§3 是依「投保薪資**總額**」計算。

    2026-08-21 與主管確認：先加總再乘、只四捨五入一次，不是逐人算再加總。
    差距會隨人數累積，這條測試就是用來擋「順手改成逐人計算」的。
    """
    from app.services.insurance import r0, wage_arrears_total

    bases = [Decimal(29500), Decimal(36300), Decimal(31800), Decimal(11100),
             Decimal(31800), Decimal(36300), Decimal(11100), Decimal(11100),
             Decimal(11100), Decimal(11100)]
    rate = Decimal(str(rates.wage_arrears_rate))

    assert sum(bases) == 221200
    assert wage_arrears_total(rates, bases) == 55          # 221,200 × 0.025% = 55.30
    # 逐人算會得到 56 —— 這正是我們**不要**的算法
    assert sum(r0(b * rate) for b in bases) == 56


def test_wage_arrears_is_prorated_by_insured_days(db, rates):
    """基數是「投保薪資 × 當月投保天數/30」，不是整月投保薪資。"""
    e = _emp(db, "WA01", labor_salary_override=11100,
             insured_on=dt.date(2026, 7, 29))              # 30 天制算 2 天
    res = calc_labor(db, rates, e, 2026, 7)
    assert res.days == 2
    assert res.wage_arrears_base == 740                    # 11,100 × 2/30


def test_per_minute_staff_are_outside_the_wage_arrears_fund(db, rates):
    """每分鐘計薪人員不提繳工資墊償（勞基法 §28 是為「常僱勞工」提繳）。

    「每分鐘計薪」就是店裡認定「不是勞工」的標記，包含雇主但不只有雇主，
    所以判斷看的是這個旗標，不是健保身分。
    """
    worker = _emp(db, "WA02", labor_salary_override=29500)
    boss = _emp(db, "WA03", labor_salary_override=29500, per_minute_pay=True)

    a = calc_labor(db, rates, worker, 2026, 7)
    b = calc_labor(db, rates, boss, 2026, 7)

    assert a.wage_arrears_base == 29500
    assert b.wage_arrears_base == 0
    assert "不提繳工資墊償" in b.note
    # 其他保費完全不受影響
    assert b.employee_fee == a.employee_fee
    assert b.employer_fee == a.employer_fee
    assert b.occupational_fee == a.occupational_fee


def test_wage_arrears_looks_only_at_the_per_minute_flag(db, rates):
    """判斷只看「每分鐘計薪」，不看健保身分。

    工資墊償是掛在勞保底下的，基數也是勞保投保薪資 —— 扯進健保會讓
    兩張保單互相牽動。代價是雇主、合夥人一定要記得勾。
    """
    partner = _emp(db, "WA04", labor_salary_override=29500,
                   health_role="B.員工", per_minute_pay=True)
    worker = _emp(db, "WA06", labor_salary_override=29500,
                  health_role="B.員工", per_minute_pay=False)
    # 健保掛 A.雇主 但沒勾 → 系統無從得知他不是勞工，照樣提繳
    owner_not_ticked = _emp(db, "WA05", labor_salary_override=29500,
                            health_role="A.雇主", per_minute_pay=False)
    # 健保掛 A.雇主 且有勾 → 排除。健保身分沒有影響，勾選才有
    owner_ticked = _emp(db, "WA08", labor_salary_override=29500,
                        health_role="A.雇主", per_minute_pay=True)

    assert calc_labor(db, rates, partner, 2026, 7).wage_arrears_base == 0
    assert calc_labor(db, rates, owner_ticked, 2026, 7).wage_arrears_base == 0
    assert calc_labor(db, rates, worker, 2026, 7).wage_arrears_base == 29500
    assert calc_labor(db, rates, owner_not_ticked, 2026, 7).wage_arrears_base == 29500


def test_older_workers_still_pay_into_the_wage_arrears_fund(db, rates):
    """滿 65 歲、已領老年給付再受僱的人**不適用就業保險，但仍然是勞工**。

    所以判斷不能用「不適用就業保險」當條件，那會把他們一起排除掉。
    """
    senior = _emp(db, "WA07", labor_salary_override=29500,
                  health_role="B.員工", employment_insured=False)
    res = calc_labor(db, rates, senior, 2026, 7)
    assert res.employment_insured is False
    assert res.wage_arrears_base == 29500


def test_untucked_owner_gets_a_reminder_but_the_number_is_unchanged(db, rates):
    """看起來像雇主卻沒勾的，出提醒讓主管確認 —— 但提醒不參與計算。"""
    owner = _emp(db, "WA09", labor_salary_override=29500,
                 health_role="A.雇主", per_minute_pay=False)
    res = calc_labor(db, rates, owner, 2026, 7)
    assert "請確認" in res.note
    assert res.wage_arrears_base == 29500        # 提示歸提示，數字不動

    owner.per_minute_pay = True
    db.flush()
    res = calc_labor(db, rates, owner, 2026, 7)
    assert "請確認" not in res.note
    assert res.wage_arrears_base == 0


# ═══════════════════════════════════════════════════════════════════
#  收店班：班表結束前 30 分鐘內打卡，一律算到班表結束時間
# ═══════════════════════════════════════════════════════════════════

def test_closing_shift_punches_round_up_to_the_scheduled_end(db):
    """22:30 的班，22:01 / 22:18 / 22:28 打卡都算做到 22:30。"""
    e = _emp(db, "CS01", employment_type="計時", hourly_rate=Decimal(200))
    for hh, mm in ((22, 1), (22, 18), (22, 28), (22, 30)):
        r = att.resolve_times(dt.time(14, 0), dt.time(hh, mm),
                              dt.time(14, 0), dt.time(22, 30), "排班表", 15)
        assert r.effective_out == dt.time(22, 30), f"{hh}:{mm:02d}"
        assert r.early_leave_minutes == 0, "補到班表結束就不該再標早退"


def test_leaving_before_the_grace_window_is_still_docked(db):
    """21:59 打卡 → 還沒進入寬限範圍，照常無條件捨去到 21:45。"""
    r = att.resolve_times(dt.time(14, 0), dt.time(21, 59),
                          dt.time(14, 0), dt.time(22, 30), "排班表", 15)
    assert r.effective_out == dt.time(21, 45)
    assert r.early_leave_minutes == 31


def test_staying_later_than_the_close_still_gets_paid(db):
    """待更久的人不受影響，照樣走無條件捨去 —— 這條規則只會往上補。"""
    r = att.resolve_times(dt.time(14, 0), dt.time(22, 50),
                          dt.time(14, 0), dt.time(22, 30), "排班表", 15)
    assert r.effective_out == dt.time(22, 45)


def test_day_shifts_do_not_get_the_closing_grace(db):
    """日班提早半小時走是早退，不是收店 —— 18:30 的班 18:05 打卡不補。"""
    r = att.resolve_times(dt.time(10, 0), dt.time(18, 5),
                          dt.time(10, 0), dt.time(18, 30), "排班表", 15)
    assert r.effective_out == dt.time(18, 0)
    assert r.early_leave_minutes == 25


def test_closing_grace_flows_through_to_hours_and_pay(db):
    """整條算下來：22:18 打卡的人拿到和 22:30 一樣的時數。"""
    e = _emp(db, "CS02", employment_type="計時", hourly_rate=Decimal(200))
    hours = []
    for out in (dt.time(22, 18), dt.time(22, 30)):
        # 不進資料庫，recalc_day 只需要這幾個欄位
        row = AttendanceDay(employee_id=e.id, work_date=dt.date(2026, 7, 6),
                            day_type="平日", punch_in=dt.time(14, 0), punch_out=out,
                            shift_in=dt.time(14, 0), shift_out=dt.time(22, 30),
                            shift_source="排班表", extra_minutes=0,
                            break_manual=False, break_minutes=0)
        att.recalc_day(row, e, 15, gaps=[])
        hours.append(row.actual_hours)
    assert hours[0] == hours[1] == pytest.approx(8.0)


# ═══════════════════════════════════════════════════════════════════
#  員工詳細頁的保費試算月份
# ═══════════════════════════════════════════════════════════════════

def test_resigned_staff_default_to_their_last_employed_month(db, rates):
    """離職三個月的人還顯示這個月的保費，只會讓人以為系統壞了。"""
    from app.routers.people import _preview_period_for

    for m in (6, 7, 8, 9):
        db.add(PayPeriod(year=2026, month=m, rate_set_id=rates.id))
    db.flush()
    periods = db.scalars(select(PayPeriod)
                         .where(PayPeriod.year == 2026)
                         .order_by(PayPeriod.month.desc())).all()

    left = _emp(db, "PV01", hired_on=dt.date(2025, 1, 1),
                resigned_on=dt.date(2026, 7, 15))
    still_here = _emp(db, "PV02", hired_on=dt.date(2025, 1, 1))

    assert _preview_period_for(db, left, "", periods)[1:] == (2026, 7)
    assert _preview_period_for(db, still_here, "", periods)[1:] == (2026, 9)
    # 網址指定的月份優先，離職與否都一樣
    assert _preview_period_for(db, left, "2026-09", periods)[1:] == (2026, 9)
    # 亂填的月份不能讓整頁 500
    for bad in ("", "abc", "2026-13", "2026-", "9999"):
        y, m = _preview_period_for(db, still_here, bad, periods)[1:]
        assert 1 <= m <= 12 and y > 2000
