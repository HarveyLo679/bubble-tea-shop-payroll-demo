# -*- coding: utf-8 -*-
"""端對端：建期間 → 匯入合成打卡 CSV → 核算 → 請假 → 獎金 → 薪資清冊 → 匯出。

用 app/ 的正式程式碼跑一次完整月結，資料庫用暫存檔，不會動到正式資料。
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from sqlalchemy import select                                    # noqa: E402
from app.db import SessionLocal                                  # noqa: E402
from app.models import (Adjustment, AttendanceDay, Dependant,    # noqa: E402
                        Employee, Holiday, LeaveRecord, LeaveType,
                        Mileage, PayPeriod, PayrollLine, PunchRecord, RateSet)
from app.services import attendance as att                       # noqa: E402
from app.services import bonus as bonus_svc                      # noqa: E402
from app.services import excel_export                            # noqa: E402
from app.services import leave as leave_svc                      # noqa: E402
from app.services import payroll as payroll_svc                  # noqa: E402

WORK_DATE = dt.date(2026, 7, 14)


@pytest.fixture
def db():
    """conftest.py 已把資料庫指到暫存目錄並載入種子資料。"""
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def people(db):
    """建立兩個代表性員工：一個正職店長、一個計時（帶眷屬與勞退自提 3%）。"""
    a = Employee(code="WF-MGR", name="正職店長", employment_type="正職",
                 title="店長", hired_on=dt.date(2024, 8, 13),
                 insured_on=dt.date(2024, 8, 13),
                 health_insured_on=dt.date(2024, 8, 13),
                 base_monthly=Decimal(28500), attendance_allowance=Decimal(1500),
                 overtime_allowance=Decimal(1500),
                 supervisor_allowance=Decimal(3000),
                 bank_account="0000-000-000001", pension_self_rate=0.06)
    b = Employee(code="WF-PART", name="計時夥伴", employment_type="計時",
                 hired_on=dt.date(2024, 9, 6), insured_on=dt.date(2024, 9, 6),
                 health_insured_on=dt.date(2024, 9, 6),
                 hourly_rate=Decimal(205), hours_per_day=6, days_per_week=4,
                 bank_account="0000-000-000002", pension_self_rate=0.03)
    db.add_all([a, b])
    db.flush()
    db.add(Dependant(employee_id=b.id, name="眷屬甲", relation="子女",
                     insured_on=dt.date(2025, 1, 1)))
    db.flush()
    return a, b


@pytest.fixture
def period(db, people):
    p = PayPeriod(year=2026, month=7, revenue=Decimal(1230000), bad_reviews=0,
                  target_divisor=2,
                  rate_set_id=db.scalars(select(RateSet)).first().id)
    db.add(p)
    db.flush()
    return p


@pytest.fixture
def imported_punches(db, period, people):
    manager, hourly = people
    csv = f"""員工編號,打卡日期,上班_下班時間
{manager.code},{WORK_DATE},09:12 ~
{manager.code},{WORK_DATE},09:15 ~ 13:00
{manager.code},{WORK_DATE},13:29 ~ 17:45
{hourly.code},{WORK_DATE},10:00 ~ 16:30
WF-UNKNOWN,{WORK_DATE},11:00 ~ 14:00
{hourly.code},2026-08-01,10:00 ~ 16:30
"""
    return att.import_punches(db, period, csv.encode("utf-8"))


@pytest.fixture
def attendance_ready(db, period, imported_punches):
    att.rebuild_attendance(db, period)


# ═══════════════════════════════════════════════════════════════════

def test_seed_loaded(db):
    from app.models import Bracket, BonusRule
    assert db.scalars(select(Bracket)).all()
    assert db.scalars(select(BonusRule)).all()
    assert db.scalars(select(LeaveType)).all()


def test_import_synthetic_punch_csv(imported_punches):
    assert imported_punches.total == 6
    assert imported_punches.imported == 5
    assert imported_punches.skipped == 1
    assert imported_punches.dates == {WORK_DATE}


def test_multiple_punches_merge_into_one_day(db, period, people, attendance_ready):
    """同一天的完整打卡段合為一列，略過沒有下班時間的重複打卡。"""
    manager, _ = people
    row = db.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == period.id,
        AttendanceDay.employee_id == manager.id)).one()
    assert row.work_date == WORK_DATE
    assert row.punch_in == dt.time(9, 15)
    assert row.punch_out == dt.time(17, 45)
    assert row.break_minutes == 30
    assert row.break_late_minutes == 0


def test_unmatched_punch_is_flagged(db, period, imported_punches):
    unmatched = db.scalars(select(PunchRecord).where(
        PunchRecord.period_id == period.id,
        PunchRecord.employee_id.is_(None))).one()
    assert unmatched.employee_code == "WF-UNKNOWN"
    assert unmatched.problem == "查無此員工"


def test_manual_edit_survives_rebuild(db, period, people, attendance_ready):
    a, _ = people
    day = db.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == period.id,
        AttendanceDay.employee_id == a.id)).one()
    day.manual = True
    day.day_type = "國定假日"
    db.flush()
    att.rebuild_attendance(db, period, keep_manual=True)
    db.refresh(day)
    assert day.day_type == "國定假日", "手改的日別被重新核算覆蓋了"
    day.manual = False
    day.day_type = "平日"
    db.flush()


# ═══════════════════════════════════════════════════════════════════

def test_holiday_changes_overtime(db, period, people, attendance_ready):
    """把某天設成國定假日，計時人員的加班費要翻倍。"""
    _a, b = people
    day = db.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == period.id,
        AttendanceDay.employee_id == b.id)).one()

    day.day_type = "平日"
    att.recalc_day(day, b)
    db.flush()
    weekday_normal = day.normal_hours

    db.add(Holiday(date=day.work_date, day_type="國定假日", name="測試國定假日"))
    db.flush()
    att.rebuild_attendance(db, period, keep_manual=False)
    db.refresh(day)

    assert day.day_type == "國定假日"
    assert day.normal_hours == 0, "國定假日不應有正常班時數"
    assert day.ot_hours > 0
    assert day.ot_pay_holiday > 0, "國定假日 8 小時內加給應標記為免稅"

    # 還原
    h = db.scalars(select(Holiday).where(Holiday.date == day.work_date)).first()
    db.delete(h)
    db.flush()
    att.rebuild_attendance(db, period, keep_manual=False)
    db.refresh(day)
    assert day.normal_hours == weekday_normal


@pytest.fixture
def half_pay_leave(db, period, people):
    _a, b = people
    sick = db.scalars(select(LeaveType).where(LeaveType.code == "病假A")).first()

    rec = LeaveRecord(period_id=period.id, employee_id=b.id,
                      leave_type_id=sick.id, leave_date=dt.date(2026, 7, 20),
                      start_time=dt.time(9, 0), end_time=dt.time(17, 0),
                      break_minutes=0, minutes=480,
                      keeps_attendance_bonus=sick.keeps_attendance_bonus,
                      pay_ratio=sick.pay_ratio)
    rec.deduction = leave_svc.calc_deduction(rec, b.effective_hourly)
    db.add(rec)
    db.flush()

    return rec


def test_leave_deduction_half_pay(db, period, people, half_pay_leave):
    """半薪假扣除應付時薪的一半。"""
    _, hourly = people
    assert half_pay_leave.pay_ratio == 0.5
    assert half_pay_leave.deduction == Decimal(-820)
    summary = leave_svc.summarize(db, period, hourly)
    assert summary.loses_attendance_bonus is True, "病假應扣全勤"
    assert summary.deduction_lose == Decimal(-820)


def test_bonus_split(db, period, attendance_ready):
    """依合成營業額試算店長獎金及零差評獎金分配。"""
    emps = payroll_svc.eligible_employees(db, period)
    res = bonus_svc.calculate(db, period, emps)

    assert res.zero_review_pool == Decimal(9840)     # 1230000 × 0.8%
    assert res.pool_fulltime == Decimal(3936)        # × 40%
    assert res.pool_parttime == Decimal(5904)        # × 60%

    by_name = {l.name: l for l in res.lines}
    mgr = by_name["正職店長"]
    assert mgr.manager == Decimal(8610)             # 1230000 × 0.7% × 30/30
    assert mgr.target == Decimal(0), "店長不領達標獎金"
    assert mgr.zero_review == Decimal(0), "店長不參與零差評獎金分配"

    part = by_name["計時夥伴"]
    assert part.manager == Decimal(0)
    assert part.zero_review == res.pool_parttime, "唯一計時人員應獨得計時池"


def test_bad_review_blocks_zero_review_bonus(db, period, attendance_ready):
    period.bad_reviews = 1
    db.flush()
    res = bonus_svc.calculate(db, period, payroll_svc.eligible_employees(db, period))
    assert res.zero_review_pool == 0
    assert any("負評" in n for n in res.notes)
    period.bad_reviews = 0
    db.flush()


# ═══════════════════════════════════════════════════════════════════

@pytest.fixture
def payroll_ready(db, period, people, attendance_ready, half_pay_leave):
    a, b = people
    db.add(Mileage(period_id=period.id, employee_id=a.id, km=25,
                   rate=Decimal(2), amount=Decimal(50)))
    db.add(Adjustment(period_id=period.id, employee_id=a.id,
                      kind="三節禮金", amount=Decimal(2000)))
    db.add(Adjustment(period_id=period.id, employee_id=a.id,
                      kind="已付現金", amount=Decimal(-2000)))
    db.add(Adjustment(period_id=period.id, employee_id=b.id,
                      kind="其他代扣", amount=Decimal(-300), note="帽子"))
    db.flush()

    return payroll_svc.run(db, period)


def test_payroll_run(db, period, payroll_ready):
    assert payroll_ready.lines == 2

    lines = {e.name: l for l, e in payroll_svc.lines_for(db, period)}

    mgr = lines["正職店長"]
    assert mgr.worked_days == 30
    assert mgr.base_pay == Decimal(28500)
    assert mgr.attendance_allowance == Decimal(1500)
    assert mgr.supervisor_allowance == Decimal(3000)
    assert mgr.manager_bonus == Decimal(8610)
    assert mgr.mileage == Decimal(50)
    assert mgr.cash_paid == Decimal(-2000)
    # 約定薪資 34500 → 勞保級距 34800、健保 34800、勞退 34800
    assert mgr.labor_salary == 34800
    assert mgr.employer_pension == Decimal(2088)     # 34800 × 6%
    assert mgr.pension_self == Decimal(-2088)        # 自提 6%

    part = lines["計時夥伴"]
    assert part.base_pay == 0 and part.hourly_pay > 0
    assert part.attendance_allowance == 0, "有病假就不該有全勤津貼"
    assert part.other_deduction == Decimal(-300)
    assert part.pension_self == Decimal(-600)        # 20008 × 3% = 600.24 → 600
    # 本人 + 1 位眷屬，各 458
    assert part.health_fee == Decimal(-916)


def test_payroll_math_is_internally_consistent(db, period, payroll_ready):
    """應發 − 各項代扣 ＝ 轉帳金額。"""
    for line, emp in payroll_svc.lines_for(db, period):
        gross = Decimal(line.gross_fulltime or 0) + Decimal(line.gross_parttime or 0)
        deductions = sum(Decimal(getattr(line, f) or 0) for f in
                         ("tax_withheld", "labor_fee", "health_fee",
                          "supplement_fee", "pension_self", "other_deduction",
                          "cash_paid"))
        assert Decimal(line.transfer_amount) == max(Decimal(0), gross + deductions), \
            f"{emp.name} 的轉帳金額對不上"


def test_taxable_salary_excludes_tax_free_items(db, period, payroll_ready):
    for line, emp in payroll_svc.lines_for(db, period):
        gross = Decimal(line.gross_fulltime or 0) + Decimal(line.gross_parttime or 0)
        expected = (gross - Decimal(line.ot_tax_free or 0)
                    - Decimal(line.ot_tax_free_holiday or 0)
                    - Decimal(line.annual_leave_cash or 0)
                    + Decimal(line.pension_self or 0))
        assert Decimal(line.taxable_salary) == expected, \
            f"{emp.name} 的應稅薪資未正確排除免稅項目"


def test_locked_period_rejects_rerun(db, period, payroll_ready):
    period.locked = True
    db.flush()
    with pytest.raises(ValueError, match="已鎖定"):
        payroll_svc.run(db, period)
    period.locked = False
    db.flush()


def test_rerun_is_idempotent(db, period, payroll_ready):
    before = {e.name: Decimal(l.transfer_amount)
              for l, e in payroll_svc.lines_for(db, period)}
    payroll_svc.run(db, period)
    after = {e.name: Decimal(l.transfer_amount)
             for l, e in payroll_svc.lines_for(db, period)}
    assert before == after, "重複試算得到不同結果"
    assert db.scalar(select(__import__("sqlalchemy").func.count())
                     .select_from(PayrollLine)
                     .where(PayrollLine.period_id == period.id)) == 2, "重算產生重複列"


def test_mid_month_hire_is_prorated(db, period, payroll_ready):
    """月中到職：底薪、津貼、保費都要按比例。"""
    e = Employee(code="MID01", name="月中到職", employment_type="正職",
                 hired_on=dt.date(2026, 7, 16), insured_on=dt.date(2026, 7, 16),
                 health_insured_on=dt.date(2026, 7, 16),
                 base_monthly=Decimal(30000), attendance_allowance=Decimal(1500))
    db.add(e)
    db.flush()
    payroll_svc.run(db, period)
    line = {emp.name: l for l, emp in payroll_svc.lines_for(db, period)}["月中到職"]

    assert line.worked_days == 15
    assert line.base_pay == Decimal(15000)                 # 30000 × 15/30
    assert line.attendance_allowance == Decimal(0), "未滿月不發全勤津貼"
    assert line.insured_days == 15


# ═══════════════════════════════════════════════════════════════════

def test_excel_exports_all_build(db, period, payroll_ready):
    for builder in (excel_export.payroll_book, excel_export.transfer_book,
                    excel_export.insurance_book, excel_export.attendance_book,
                    excel_export.accountant_book):
        data = builder(db, period)
        assert data[:2] == b"PK", f"{builder.__name__} 沒有產生有效的 xlsx"
        assert len(data) > 3000


# ═══════════════════════════════════════════════════════════════════
#  遲到：每月累計 30 分鐘寬限
# ═══════════════════════════════════════════════════════════════════

def _set_late(db, period, employee, minutes_per_day: list[int]):
    """直接塞出勤資料，模擬每天遲到 N 分鐘（班表 10:00–18:30）。"""
    from app.models import AttendanceDay, WorkShift
    from app.services import attendance as att_svc
    db.query(AttendanceDay).filter(
        AttendanceDay.period_id == period.id,
        AttendanceDay.employee_id == employee.id).delete()
    db.query(WorkShift).filter(WorkShift.employee_id == employee.id).delete()
    db.flush()
    for i, late in enumerate(minutes_per_day):
        day = dt.date(2026, 7, 1 + i)
        db.add(WorkShift(employee_id=employee.id, work_date=day,
                         start_time=dt.time(10, 0), end_time=dt.time(18, 30)))
        row = AttendanceDay(
            period_id=period.id, employee_id=employee.id, work_date=day,
            day_type="平日", punch_in=dt.time(10, late // 60 * 60 + late % 60)
            if late < 60 else dt.time(10 + late // 60, late % 60),
            punch_out=dt.time(18, 30),
            shift_in=dt.time(10, 0), shift_out=dt.time(18, 30),
            shift_source="排班表", manual=False, break_minutes=0)
        att_svc.recalc_day(row, employee)
        db.add(row)
    db.flush()


def test_late_within_grace_not_deducted(db, period, people):
    """正職當月累計遲到 25 分（未達 30 分寬限）→ 不扣薪。"""
    mgr, _ = people
    _set_late(db, period, mgr, [10, 10, 5])
    payroll_svc.run(db, period)
    line = {e.name: l for l, e in payroll_svc.lines_for(db, period)}["正職店長"]
    assert line.late_minutes == 25
    assert line.late_paid_minutes == 0
    assert line.late_deduction == Decimal(0)


def test_late_over_threshold_deducts_everything(db, period, people):
    """累計 45 分 → 超過 30 分門檻，連門檻內那 30 分一起扣，共 45 分。"""
    mgr, _ = people
    _set_late(db, period, mgr, [20, 15, 10])
    payroll_svc.run(db, period)
    line = {e.name: l for l, e in payroll_svc.lines_for(db, period)}["正職店長"]
    assert line.late_minutes == 45
    assert line.late_paid_minutes == 45
    # 正職時薪 = (34500-1500)/30/8 = 137.5 → 45 分鐘 = 103.125 → 103
    assert line.late_deduction == Decimal(-103)


def test_late_within_threshold_not_deducted(db, period, people):
    """累計剛好 30 分 → 沒有超過門檻，完全不扣。"""
    mgr, _ = people
    _set_late(db, period, mgr, [20, 10])
    payroll_svc.run(db, period)
    line = {e.name: l for l, e in payroll_svc.lines_for(db, period)}["正職店長"]
    assert line.late_minutes == 30
    assert line.late_paid_minutes == 0
    assert line.late_deduction == Decimal(0)


def test_late_deduction_reduces_transfer(db, period, people):
    """遲到扣薪要真的反映在轉帳金額上。"""
    mgr, _ = people
    _set_late(db, period, mgr, [60])
    payroll_svc.run(db, period)
    line = {e.name: l for l, e in payroll_svc.lines_for(db, period)}["正職店長"]
    gross = Decimal(line.gross_fulltime) + Decimal(line.gross_parttime)
    deductions = sum(Decimal(getattr(line, f) or 0) for f in
                     ("tax_withheld", "labor_fee", "health_fee", "supplement_fee",
                      "pension_self", "other_deduction", "cash_paid"))
    assert line.late_deduction < 0
    assert Decimal(line.transfer_amount) == max(Decimal(0), gross + deductions)


def test_hourly_and_fulltime_follow_the_same_late_rule(db, period, people):
    """遲到只罰一次（每月門檻），正職和計時規則完全一樣。

    以前計時人員遲到會直接少算當天時數，所以刻意不再扣一次；
    現在遲到不影響時數，兩邊統一由門檻處理。
    """
    _, part = people
    _set_late(db, period, part, [30, 30, 30])     # 累計 90 分
    payroll_svc.run(db, period)
    line = {e.name: l for l, e in payroll_svc.lines_for(db, period)}["計時夥伴"]
    assert line.late_minutes == 90
    assert line.late_paid_minutes == 90, "超過門檻就全額扣"
    assert line.late_deduction == Decimal(-308)   # 90 分 × 205/60
