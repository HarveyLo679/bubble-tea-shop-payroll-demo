# -*- coding: utf-8 -*-
"""2026-08 檢查出來的問題，每一條都留一個測試守著，避免以後又改回去。"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import (AttendanceDay, Employee, PayPeriod, PunchRecord,
                        RateSet)
from app.services import attendance as att
from app.services import payroll as payroll_svc
from app.services.insurance import calc_health, covered_days


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def rates(db):
    return db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()


def _period(db, rates, month=7):
    p = PayPeriod(year=2026, month=month, rate_set_id=rates.id)
    db.add(p)
    db.flush()
    return p


def _emp(db, code, **kw):
    kw.setdefault("employment_type", "計時")
    kw.setdefault("hourly_rate", Decimal(200))
    kw.setdefault("hours_per_day", 8)
    kw.setdefault("days_per_week", 5)
    kw.setdefault("hired_on", dt.date(2025, 1, 1))
    e = Employee(code=code, name=f"測試{code}", **kw)
    db.add(e)
    db.flush()
    return e


# ═══════════════════════════════════════════════════════════════════
#  ① 週末不再自動當成休息日／例假日
# ═══════════════════════════════════════════════════════════════════

def test_weekend_is_a_normal_day_unless_declared(db):
    """飲料店七天營業，人員的例假跟著自己的週期走，不是日曆上的週末。

    照週末推定的話，時薪 200 的人上三天 24 小時會從 4,800 變成 7,340。
    """
    assert att.day_type_for(db, dt.date(2026, 7, 4)) == "平日"   # 週六
    assert att.day_type_for(db, dt.date(2026, 7, 5)) == "平日"   # 週日
    assert att.day_type_for(db, dt.date(2026, 7, 3)) == "平日"   # 週五


def test_declared_holiday_still_wins(db):
    """在「假日認定」指定的日子仍然照指定的倍率算。"""
    from app.models import Holiday
    d = dt.date(2026, 7, 4)
    holidays = {d: Holiday(date=d, day_type="國定假日", name="測試")}
    assert att.day_type_for(db, d, holidays) == "國定假日"


def test_weekend_shift_paid_at_normal_rate(db, rates):
    """同樣 8 小時，週六與平日的計薪時數要一樣。"""
    p = _period(db, rates)
    e = _emp(db, "BF01")
    for day in (dt.date(2026, 7, 3), dt.date(2026, 7, 4), dt.date(2026, 7, 5)):
        db.add(PunchRecord(period_id=p.id, employee_id=e.id, employee_code=e.code,
                           work_date=day, punch_in=dt.time(10, 0),
                           punch_out=dt.time(18, 30)))
    db.flush()
    att.rebuild_attendance(db, p)
    m = att.summarize(db, p, e)
    assert m.normal_hours == 24.0
    assert m.ot_pay == 0


# ═══════════════════════════════════════════════════════════════════
#  ② 重新匯入打卡要清掉舊的出勤日
# ═══════════════════════════════════════════════════════════════════

def _csv(code, name, days):
    head = "員工編號,員工姓名,打卡日期,上班/下班時間\n"
    body = "".join(f'="{code}",{name},2026-07-{d:02d},10:00 ~ 18:30\n' for d in days)
    return (head + body).encode()


def test_reimport_removes_days_that_no_longer_have_punches(db, rates):
    """主管匯錯檔案重匯時，舊出勤日如果留著，時數會一直累積在薪資裡。"""
    p = _period(db, rates)
    e = _emp(db, "BF02")

    att.import_punches(db, p, _csv(e.code, e.name, [6, 7, 8, 9, 10]))
    att.rebuild_attendance(db, p)
    assert att.summarize(db, p, e).normal_hours == 40.0

    att.import_punches(db, p, _csv(e.code, e.name, [6, 7]))
    stats = att.rebuild_attendance(db, p)
    assert stats["removed"] == 3
    assert att.summarize(db, p, e).normal_hours == 16.0


def test_manual_day_is_kept_and_reported(db, rates):
    """手動改過的日期不刪，但要講出來讓主管自己判斷。"""
    p = _period(db, rates)
    e = _emp(db, "BF03")
    att.import_punches(db, p, _csv(e.code, e.name, [6, 7]))
    att.rebuild_attendance(db, p)

    row = db.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == p.id,
        AttendanceDay.work_date == dt.date(2026, 7, 7))).first()
    row.manual = True
    db.flush()

    att.import_punches(db, p, _csv(e.code, e.name, [6]))
    stats = att.rebuild_attendance(db, p)
    assert stats["removed"] == 0
    assert any("手動修改過" in w for w in stats["warnings"])


# ═══════════════════════════════════════════════════════════════════
#  ③ 月底最後一天到職
# ═══════════════════════════════════════════════════════════════════

def test_hired_on_the_31st_still_gets_paid(db, rates):
    """31 日到職算 1 天。算成 0 天的話這個人會整個從薪資清冊消失。"""
    assert covered_days(2026, 7, dt.date(2026, 7, 31), None) == 1
    assert covered_days(2026, 7, dt.date(2026, 7, 30), None) == 1
    assert covered_days(2026, 7, dt.date(2026, 7, 29), None) == 2

    p = _period(db, rates)
    e = _emp(db, "BF04", hired_on=dt.date(2026, 7, 31))
    assert e.code in [x.code for x in payroll_svc.eligible_employees(db, p)]


def test_resigned_on_the_31st_counts_full_month(db):
    assert covered_days(2026, 7, dt.date(2025, 1, 1), dt.date(2026, 7, 31)) == 30


# ═══════════════════════════════════════════════════════════════════
#  ④ 還沒加保就不該有投保金額
# ═══════════════════════════════════════════════════════════════════

def test_health_salary_blank_before_enrolment(db, rates):
    e = _emp(db, "BF05", employment_type="正職", base_monthly=Decimal(40000),
             health_insured_on=dt.date(2026, 12, 1))
    r = calc_health(db, rates, e, 2026, 7)
    assert r.insured_salary == 0
    assert r.employee_fee == 0


def test_health_salary_blank_after_withdrawal(db, rates):
    e = _emp(db, "BF06", employment_type="正職", base_monthly=Decimal(40000),
             health_insured_on=dt.date(2025, 1, 1),
             health_uninsured_on=dt.date(2026, 3, 31))
    r = calc_health(db, rates, e, 2026, 7)
    assert r.insured_salary == 0


# ═══════════════════════════════════════════════════════════════════
#  ⑤ 投保金額欄位不能因為打了逗號就整頁壞掉
# ═══════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("raw,expected", [
    ("29500", 29500),
    ("29,500", 29500),      # 千分位
    ("29，500", 29500),     # 全形逗號
    ("29500.0", 29500),     # 瀏覽器允許送出的小數
    ("1e5", 100000),        # type=number 也接受科學記號
    (" 29500 ", 29500),
    ("", None),
    ("0", None),            # 0 ＝ 不指定
    ("abc", None),          # 看不懂就當沒填，不能丟例外
    (None, None),
])
def test_insured_salary_input_never_crashes(raw, expected):
    from app.routers.people import _int
    assert _int(raw) == expected


# ═══════════════════════════════════════════════════════════════════
#  ⑥ 遲到門檻：超過就全扣
# ═══════════════════════════════════════════════════════════════════

def _set_late(db, period, emp, minutes_each):
    for i, mins in enumerate(minutes_each, start=1):
        db.add(AttendanceDay(period_id=period.id, employee_id=emp.id,
                             work_date=dt.date(2026, 7, i), day_type="平日",
                             late_minutes=mins, break_late_minutes=0,
                             actual_hours=8, normal_hours=8))
    db.flush()


def test_threshold_is_a_line_not_an_allowance(db, rates):
    """29 分不扣、31 分全扣 31 分 —— 門檻不是每月固定送的免罰額度。"""
    p = _period(db, rates)
    under = _emp(db, "BF07", employment_type="正職", base_monthly=Decimal(36000))
    _set_late(db, p, under, [29])
    payroll_svc.run(db, p)
    line = {e.code: l for l, e in payroll_svc.lines_for(db, p)}["BF07"]
    assert line.late_minutes == 29
    assert line.late_paid_minutes == 0

    p2 = _period(db, rates, month=8)
    over = _emp(db, "BF08", employment_type="正職", base_monthly=Decimal(36000))
    db.add(AttendanceDay(period_id=p2.id, employee_id=over.id,
                         work_date=dt.date(2026, 8, 1), day_type="平日",
                         late_minutes=31, break_late_minutes=0,
                         actual_hours=8, normal_hours=8))
    db.flush()
    payroll_svc.run(db, p2)
    line2 = {e.code: l for l, e in payroll_svc.lines_for(db, p2)}["BF08"]
    assert line2.late_paid_minutes == 31, "超過門檻就連門檻內的都要扣"


# ═══════════════════════════════════════════════════════════════════
#  ⑧ 勞退提繳工資跟著申報的級距走
# ═══════════════════════════════════════════════════════════════════

def test_pension_follows_the_declared_bracket_not_table_floor(db, rates):
    """勾「一律最低級距」的計時人員：勞保申報 11,100，勞退就是 11,100。

    不能取勞退表的第一級 1,500 —— 那是給月提繳工資真的只有 1,500 元的人用的，
    拿來當最低級距會讓公司每月只提繳 90 元而不是 666 元。
    """
    from app.services.insurance import calc_labor, calc_pension
    e = _emp(db, "BF20", hours_per_day=6, insured_on=dt.date(2025, 1, 1),
             health_insured_on=dt.date(2025, 1, 1), use_minimum_bracket=True)
    labor = calc_labor(db, rates, e, 2026, 7)
    pension = calc_pension(db, rates, e, 2026, 7, labor.days)

    assert labor.insured_salary == 11100
    assert pension.pension_salary == 11100
    assert pension.pension_salary == labor.insured_salary
    assert pension.employer_fee == Decimal(666)


def test_declared_bracket_does_not_move_with_monthly_hours(db, rates):
    """級距是主管向勞保局申報的，不隨當月時數浮動。

    這個月上 3 萬、下個月上 1 萬就要重新申報一次，實務上不可行。
    """
    from app.services.insurance import calc_pension
    e = _emp(db, "BF21", insured_on=dt.date(2025, 1, 1),
             health_insured_on=dt.date(2025, 1, 1), use_minimum_bracket=True)
    seen = set()
    for hours in (3, 6, 10):
        e.hours_per_day = hours
        db.flush()
        seen.add(calc_pension(db, rates, e, 2026, 7, 30).pension_salary)
    assert seen == {11100}, "提繳工資不該隨當月時數變動"


def test_pension_override_still_wins(db, rates):
    """主管手動指定的級距優先於任何自動判斷。"""
    from app.services.insurance import calc_pension
    e = _emp(db, "BF22", insured_on=dt.date(2025, 1, 1),
             health_insured_on=dt.date(2025, 1, 1), use_minimum_bracket=True,
             pension_salary_override=15840)
    assert calc_pension(db, rates, e, 2026, 7, 30).pension_salary == 15840


def test_pension_without_flag_follows_agreed_salary(db, rates):
    """沒勾的人照約定薪資查表，行為不變。"""
    from app.services.insurance import calc_pension
    e = _emp(db, "BF23", employment_type="正職", base_monthly=Decimal(35000),
             insured_on=dt.date(2025, 1, 1), health_insured_on=dt.date(2025, 1, 1))
    assert calc_pension(db, rates, e, 2026, 7, 30).pension_salary == 36300


# ═══════════════════════════════════════════════════════════════════
#  ⑨ 職保獨立於勞保（職保法自 111/5/1 施行，沒有年齡上限）
# ═══════════════════════════════════════════════════════════════════

def _occ(db, rates, code, **kw):
    from app.services.insurance import calc_labor
    kw.setdefault("employment_type", "正職")
    kw.setdefault("base_monthly", Decimal(32000))
    kw.setdefault("hired_on", dt.date(2020, 1, 1))
    kw.setdefault("health_insured_on", dt.date(2020, 1, 1))
    kw.setdefault("occupational_insured", True)
    e = _emp(db, code, **kw)
    return e, calc_labor(db, rates, e, 2026, 7)


def test_occupational_charged_without_labor_insurance(db, rates):
    """滿 65 歲已領老年給付、不能再保勞保，職保仍然強制納保、公司全額負擔。"""
    _e, r = _occ(db, rates, "BF30", labor_insured=False, employment_insured=False,
                 insured_on=dt.date(2020, 1, 1))
    assert r.employee_fee == 0, "沒有勞保就不該收勞保費"
    assert r.occupational_days == 30
    assert r.occupational_salary == 33300
    assert r.occupational_fee == Decimal(63)


def test_occupational_works_with_no_labor_dates_at_all(db, rates):
    """沒填勞保加保日也要能算職保 —— 退回用到職日。"""
    _e, r = _occ(db, rates, "BF31", labor_insured=False, employment_insured=False,
                 insured_on=None)
    assert r.occupational_days == 30
    assert r.occupational_fee == Decimal(63)


def test_occupational_survives_labor_withdrawal_while_still_employed(db, rates):
    """65 歲退勞保、人還在上班：取消勾選勞保後，職保照算整個月。"""
    _e, r = _occ(db, rates, "BF32", labor_insured=False, employment_insured=False,
                 insured_on=dt.date(2020, 1, 1),
                 uninsured_on=dt.date(2026, 3, 31))
    assert r.days == 0
    assert r.occupational_days == 30
    assert r.occupational_fee == Decimal(63)


def test_labor_still_ticked_after_withdrawal_ends_occupational_but_warns(db, rates):
    """勞保仍勾選、只是填了退保日 → 沿用勞保退保日（合夥人整個退保的情形），
    但人還在職就要講出來，不能默默變成 0。"""
    _e, r = _occ(db, rates, "BF37", labor_insured=True, employment_insured=False,
                 insured_on=dt.date(2020, 1, 1),
                 uninsured_on=dt.date(2026, 3, 31))
    assert r.occupational_days == 0
    assert "職保天數為 0" in r.note


def test_occupational_still_counts_days_on_resignation(db, rates):
    """需求 8 不變：7/25 離職，勞保職保都算 25 天。"""
    _e, r = _occ(db, rates, "BF33", labor_insured=True, employment_insured=True,
                 insured_on=dt.date(2020, 1, 1), uninsured_on=dt.date(2026, 7, 25),
                 resigned_on=dt.date(2026, 7, 25))
    assert r.days == 25
    assert r.occupational_days == 25


def test_explicit_occupational_dates_win(db, rates):
    _e, r = _occ(db, rates, "BF34", labor_insured=False, employment_insured=False,
                 occupational_uninsured_on=dt.date(2026, 7, 10))
    assert r.occupational_days == 10


def test_unticked_occupational_charges_nothing(db, rates):
    _e, r = _occ(db, rates, "BF35", occupational_insured=False,
                 labor_insured=True, insured_on=dt.date(2020, 1, 1))
    assert r.occupational_days == 0
    assert r.occupational_fee == 0


def test_labor_fee_unaffected_by_the_split(db, rates):
    """一般員工的勞保費不能因為這次拆分而改變。"""
    _e, r = _occ(db, rates, "BF36", labor_insured=True, employment_insured=True,
                 insured_on=dt.date(2020, 1, 1))
    assert r.days == 30
    assert r.insured_salary == 33300
    # 普通事故 33300×11.5%×20% = 765.9 → 766
    # 就業保險 33300×1%×20%    =  66.6 →  67   （各段分別四捨五入後相加）
    assert r.employee_fee == Decimal(833)
    assert r.occupational_fee == Decimal(63)


# ═══════════════════════════════════════════════════════════════════
#  ⑩ 月中到職按日折算（7/2 到職 → 7 月 29 天）
# ═══════════════════════════════════════════════════════════════════

def test_mid_month_hire_prorates_all_three_day_based_insurances(db, rates):
    """7/2 到職比整月在保的人少一天：勞保、職保、勞退都要是 29 天。"""
    from app.services.insurance import calc_labor, calc_pension
    e = _emp(db, "BF40", employment_type="計時", hourly_rate=Decimal(200),
             hours_per_day=6, days_per_week=5,
             hired_on=dt.date(2026, 7, 2), insured_on=dt.date(2026, 7, 2),
             health_insured_on=dt.date(2026, 7, 2), use_minimum_bracket=True)
    labor = calc_labor(db, rates, e, 2026, 7)
    pension = calc_pension(db, rates, e, 2026, 7, labor.days)

    assert labor.days == 29
    assert labor.occupational_days == 29
    assert pension.days == 29
    # 隔月才是整月
    assert calc_labor(db, rates, e, 2026, 8).days == 30


def test_mid_month_hire_is_one_day_less_than_a_full_month_colleague(db, rates):
    """和 6 月就到職的同事比，7 月剛好少一天。"""
    from app.services.insurance import calc_labor
    kw = dict(employment_type="計時", hourly_rate=Decimal(200), hours_per_day=6,
              days_per_week=5, use_minimum_bracket=True)
    late = _emp(db, "BF41", hired_on=dt.date(2026, 7, 2),
                insured_on=dt.date(2026, 7, 2),
                health_insured_on=dt.date(2026, 7, 2), **kw)
    early = _emp(db, "BF42", hired_on=dt.date(2026, 6, 13),
                 insured_on=dt.date(2026, 6, 13),
                 health_insured_on=dt.date(2026, 6, 13), **kw)
    a = calc_labor(db, rates, late, 2026, 7)
    b = calc_labor(db, rates, early, 2026, 7)
    assert b.days - a.days == 1
    assert a.employer_fee < b.employer_fee
    assert a.occupational_fee < b.occupational_fee


def test_health_is_whole_month_even_when_hired_mid_month(db, rates):
    """健保是整月制：7/2 加保一樣收整月，不按天折算。"""
    from app.services.insurance import calc_health
    e = _emp(db, "BF43", employment_type="正職", base_monthly=Decimal(32000),
             hired_on=dt.date(2026, 7, 2),
             health_insured_on=dt.date(2026, 7, 2))
    r = calc_health(db, rates, e, 2026, 7)
    assert r.insured_salary > 0
    assert r.employee_fee > 0
    assert not r.mid_month_resign


# ═══════════════════════════════════════════════════════════════════
#  ⑪ 員工頁的投保薪資要和薪資清冊一致
# ═══════════════════════════════════════════════════════════════════

def _list_figures(db, rates, emp, year, month):
    """員工列表現在顯示什麼（見 routers/people.index）。"""
    from app.services.insurance import calc_health, calc_labor
    return (calc_labor(db, rates, emp, year, month).insured_salary,
            calc_health(db, rates, emp, year, month).insured_salary)


def test_employee_list_applies_minimum_bracket_like_payroll(db, rates):
    """列表以前直接查級距表、漏掉「一律最低級距」，
    結果畫面顯示 20,008、清冊卻是 11,100。"""
    p = _period(db, rates)
    e = _emp(db, "BF50", hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4,
             insured_on=dt.date(2025, 1, 1), health_insured_on=dt.date(2025, 1, 1),
             use_minimum_bracket=True)
    payroll_svc.run(db, p)
    line = {x.code: l for l, x in payroll_svc.lines_for(db, p)}["BF50"]

    shown_labor, shown_health = _list_figures(db, rates, e, p.year, p.month)
    assert shown_labor == line.labor_salary == 11100
    assert shown_health == line.health_salary


def test_employee_list_shows_nothing_when_not_insured_that_month(db, rates):
    """已退保的人，列表不能還顯示投保金額（清冊是 0）。"""
    p = _period(db, rates)
    e = _emp(db, "BF51", employment_type="正職", base_monthly=Decimal(32000),
             insured_on=dt.date(2020, 1, 1), uninsured_on=dt.date(2026, 3, 31),
             health_insured_on=dt.date(2020, 1, 1),
             health_uninsured_on=dt.date(2026, 3, 31))
    payroll_svc.run(db, p)
    line = {x.code: l for l, x in payroll_svc.lines_for(db, p)}["BF51"]

    shown_labor, shown_health = _list_figures(db, rates, e, p.year, p.month)
    assert (shown_labor, shown_health) == (0, 0)
    assert (line.labor_salary, line.health_salary) == (0, 0)


def test_whole_roster_matches_between_list_and_payroll(db, rates):
    """整份名冊逐人比對，不能有任何一個對不起來。"""
    p = _period(db, rates)
    for i, kw in enumerate([
        dict(use_minimum_bracket=True, insured_on=dt.date(2025, 1, 1),
             health_insured_on=dt.date(2025, 1, 1)),
        dict(employment_type="正職", base_monthly=Decimal(45000),
             insured_on=dt.date(2025, 1, 1), health_insured_on=dt.date(2025, 1, 1)),
        dict(labor_insured=False, health_role="不投保",
             insured_on=None, health_insured_on=None),
        dict(labor_salary_override=28800, insured_on=dt.date(2025, 1, 1),
             health_insured_on=dt.date(2025, 1, 1)),
        dict(insured_on=dt.date(2026, 7, 10), health_insured_on=dt.date(2026, 7, 10)),
    ]):
        _emp(db, f"BF6{i}", **kw)
    payroll_svc.run(db, p)

    for line, emp in payroll_svc.lines_for(db, p):
        shown_labor, shown_health = _list_figures(db, rates, emp, p.year, p.month)
        assert shown_labor == line.labor_salary, f"{emp.code} 勞保對不起來"
        assert shown_health == line.health_salary, f"{emp.code} 健保對不起來"


def test_stale_snapshot_is_detected(db, rates):
    """清冊是快照。改了員工設定沒重算，要抓得出來並講清楚差在哪。"""
    p = _period(db, rates)
    e = _emp(db, "BF55", hourly_rate=Decimal(206), hours_per_day=6, days_per_week=4,
             insured_on=dt.date(2025, 1, 1), health_insured_on=dt.date(2025, 1, 1),
             use_minimum_bracket=True)
    payroll_svc.run(db, p)
    assert payroll_svc.stale_check(db, p) == {}, "剛試算完不該有待重算"

    e.use_minimum_bracket = False
    db.flush()
    stale = payroll_svc.stale_check(db, p)
    assert len(stale) == 1
    assert any("勞保投保薪資" in d for d in list(stale.values())[0])

    payroll_svc.run(db, p)
    assert payroll_svc.stale_check(db, p) == {}, "重算後應該就一致了"


def test_stale_check_survives_a_period_without_rates(db):
    p = PayPeriod(year=2026, month=9, rate_set_id=None)
    db.add(p)
    db.flush()
    assert payroll_svc.stale_check(db, p) == {}


# ═══════════════════════════════════════════════════════════════════
#  ⑦ 休息：4 小時一次、超過 30 分算遲到、沒打卡就自動扣
# ═══════════════════════════════════════════════════════════════════

def test_break_comes_after_four_hours_and_is_always_30():
    assert att.auto_break_minutes(4 * 60) == 0
    assert att.auto_break_minutes(4 * 60 + 22) == 30     # 不是 22 分
    assert att.auto_break_minutes(8 * 60 + 30) == 30
    assert att.auto_break_minutes(10 * 60) == 60


def test_break_overrun_is_counted_on_top_of_the_deduction():
    """14:31 打休息 → 15:01 前要打回來，15:05 回來就是超時 4 分。

    超時 4 分會併進每月遲到門檻；不計薪的分鐘另外算 —— 一次休息最多
    只算 30 分，超過的部分是超時，不會再多扣一段（2026-08-29 起）。
    這兩件事是分開的：一個管紀律、一個管不計薪時間。
    """
    gap = att.minutes_between(dt.time(14, 31), dt.time(15, 5))
    assert gap == 34
    assert att.break_overrun([gap]) == 4
    assert att.punched_break_minutes([gap]) == 30


def test_break_overrun_feeds_the_monthly_threshold(db, rates):
    """休息超時和上班遲到累加在同一個池子裡。"""
    p = _period(db, rates)
    e = _emp(db, "BF09", employment_type="正職", base_monthly=Decimal(36000))
    db.add(AttendanceDay(period_id=p.id, employee_id=e.id,
                         work_date=dt.date(2026, 7, 1), day_type="平日",
                         late_minutes=20, break_late_minutes=15,
                         actual_hours=8, normal_hours=8))
    db.flush()
    m = att.summarize(db, p, e)
    assert m.arrive_late_minutes == 20
    assert m.break_late_minutes == 15
    assert m.late_minutes == 35, "20 + 15 = 35，超過 30 分門檻"

    payroll_svc.run(db, p)
    line = {e2.code: l for l, e2 in payroll_svc.lines_for(db, p)}["BF09"]
    assert line.late_paid_minutes == 35


def test_no_break_punch_deducts_automatically(db, rates):
    """上下班之間沒打休息 → 直接照 4 小時一次的規則扣。"""
    p = _period(db, rates)
    e = _emp(db, "BF10")
    db.add(PunchRecord(period_id=p.id, employee_id=e.id, employee_code=e.code,
                       work_date=dt.date(2026, 7, 6), punch_in=dt.time(10, 0),
                       punch_out=dt.time(18, 30)))
    db.flush()
    att.rebuild_attendance(db, p)
    row = db.scalars(select(AttendanceDay)
                     .where(AttendanceDay.period_id == p.id)).first()
    assert row.break_minutes == 30
    assert row.break_late_minutes == 0
    assert row.actual_hours == 8.0


def test_punched_break_still_deducts_a_whole_30(db, rates):
    """有打休息卡也是扣 30 分整 —— 休息 26 分不會多給 4 分鐘薪水。"""
    p = _period(db, rates)
    e = _emp(db, "BF11")
    for a, b in ((dt.time(10, 0), dt.time(13, 44)),
                 (dt.time(14, 10), dt.time(18, 30))):
        db.add(PunchRecord(period_id=p.id, employee_id=e.id, employee_code=e.code,
                           work_date=dt.date(2026, 7, 6), punch_in=a, punch_out=b))
    db.flush()
    att.rebuild_attendance(db, p)
    row = db.scalars(select(AttendanceDay)
                     .where(AttendanceDay.period_id == p.id)).first()
    assert row.break_minutes == 30, "空檔 26 分，但一律扣 30 分整"
    assert row.break_late_minutes == 0


def test_long_gap_treated_as_split_shift(db, rates):
    """兩頭班：中間 175 分鐘不計薪，兩段各自算時數與休息。"""
    p = _period(db, rates)
    e = _emp(db, "BF12")
    for a, b in ((dt.time(10, 29), dt.time(13, 32)),
                 (dt.time(16, 27), dt.time(21, 30))):
        db.add(PunchRecord(period_id=p.id, employee_id=e.id, employee_code=e.code,
                           work_date=dt.date(2026, 7, 6), punch_in=a, punch_out=b))
    db.flush()
    stats = att.rebuild_attendance(db, p)
    row = db.scalars(select(AttendanceDay)
                     .where(AttendanceDay.period_id == p.id)).first()
    # 兩段各自算：10:30~13:30 共 3 小時（不到 4 小時，不扣休息）、
    # 16:30~21:30 共 5 小時（下午 3 點後開始，整段不扣休息）→ 合計 8 小時。
    # 以前是把兩段併成「在店 485 分」去推算，多扣了 30 分鐘休息。
    assert (row.punch_in, row.punch_out) == (dt.time(10, 29), dt.time(13, 32))
    assert (row.punch_in2, row.punch_out2) == (dt.time(16, 27), dt.time(21, 30))
    assert row.break_minutes == 0
    assert row.break_late_minutes == 0, "兩頭班不能算休息超時"
    assert row.actual_hours == 8.0
    assert row.ot_hours == 0.0
    assert stats["split"] == 1
