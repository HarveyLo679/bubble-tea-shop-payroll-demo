# -*- coding: utf-8 -*-
"""三個上線阻擋項的回歸測試。

① Excel 把「1/5」存成 2025 年，整個月的班無聲無息漏掉
② 鎖定的期間還改得動營收、刪得掉請假與加扣款
③ 政策設定填 0 會讓出勤頁除以零當掉
"""
from __future__ import annotations

import datetime as dt
import io
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import (Adjustment, Employee, LeaveRecord, LeaveType,
                        PayPeriod, RateSet, WorkShift)
from app.services import policy as policy_svc
from app.services import shifts as shift_svc


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def period(db):
    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=2026, month=1, rate_set_id=rs.id)
    db.add(p)
    db.flush()
    shift_svc.ensure_defaults(db)
    return p


@pytest.fixture
def people(db):
    out = []
    for i, code in enumerate(("Y001", "Y002")):
        e = Employee(code=code, name=f"年份測試{i}", employment_type="計時",
                     hourly_rate=Decimal(200), hours_per_day=8, days_per_week=5,
                     hired_on=dt.date(2025, 1, 1))
        db.add(e)
        out.append(e)
    db.flush()
    return out


# ═══════════════════════════════════════════════════════════════════
#  ① 表頭的年份
# ═══════════════════════════════════════════════════════════════════

def test_header_date_with_wrong_year_is_still_this_month(period):
    """Excel 把手打的「1/5」存成 2025-01-05，做 2026 年 1 月的班表也要收。

    以前這裡連年份一起比，整塊表頭被當成別的月份丟掉，而且完全沒有提示。
    """
    assert shift_svc._day_from_header(dt.date(2025, 1, 5), period) \
        == dt.date(2026, 1, 5)
    assert shift_svc._day_from_header(dt.datetime(2025, 1, 31), period) \
        == dt.date(2026, 1, 31)
    assert shift_svc._day_from_header("2025-01-05", period) == dt.date(2026, 1, 5)


def test_text_and_date_cells_agree(period):
    """同一個 1/5，寫成文字和寫成日期格必須得到同一個答案。"""
    assert shift_svc._day_from_header("1/5", period) \
        == shift_svc._day_from_header("2025-01-05", period) \
        == shift_svc._day_from_header("2026/01/05", period) \
        == shift_svc._day_from_header(dt.date(2025, 1, 5), period) \
        == shift_svc._day_from_header(dt.date(2026, 1, 5), period) \
        == dt.date(2026, 1, 5)


def test_other_months_are_still_rejected(period):
    """只放寬年份，月份不對的照樣不能進來。"""
    assert shift_svc._day_from_header(dt.date(2025, 12, 31), period) is None
    assert shift_svc._day_from_header(dt.date(2026, 2, 1), period) is None


def test_leap_day_from_a_non_leap_year_is_dropped(db):
    """2024-02-29 匯到 2026 年 2 月 —— 那一天不存在，不能當掉。"""
    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    feb = PayPeriod(year=2026, month=2, rate_set_id=rs.id)
    db.add(feb)
    db.flush()
    assert shift_svc._day_from_header(dt.date(2024, 2, 29), feb) is None


def _weekly_book(people, weeks) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    for first_day, rows_by_emp in weeks:
        head = ["編號", "日期"]
        wd = ["", ""]
        for d in range(7):
            head += [first_day + dt.timedelta(days=d), ""]
            wd += ["一二三四五六日"[(first_day + dt.timedelta(days=d)).weekday()], ""]
        ws.append(head)
        ws.append(wd)
        for i, e in enumerate(people):
            row = [i + 1, e.name]
            for cell in rows_by_emp.get(i, ["休"] * 7):
                row += [cell, ""]
            ws.append(row)
        ws.append([])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_whole_month_written_as_last_year_still_imports(db, period, people):
    """主管的一月班表：1/5 起整整四週都被 Excel 標成 2025 年。

    修好以前這四塊會整塊被跳過，畫面只說「匯入 0 格」，看不出原因。
    """
    weeks = [(dt.date(2025, 1, 5) + dt.timedelta(days=7 * w),
              {0: ["10:00-18:30"] * 7, 1: ["休"] * 7}) for w in range(4)]
    res = shift_svc.import_shifts(db, period, _weekly_book(people, weeks),
                                  "一月班表.xlsx")

    # 四週 = 1/5～2/1，其中 2/1 是下個月，不該進來 → 每人 27 天
    assert res.cells == 27 * 2
    rows = db.scalars(select(WorkShift)
                      .where(WorkShift.employee_id == people[0].id)).all()
    assert len(rows) == 27, "第一個人 1/5～1/31 每天都有班（第二個人整月休）"
    assert all(r.work_date.year == 2026 for r in rows), "要存成 2026 年"
    assert min(r.work_date for r in rows) == dt.date(2026, 1, 5)
    assert max(r.work_date for r in rows) == dt.date(2026, 1, 31)


def test_import_reports_which_days_it_covered(db, period, people):
    """匯進來哪幾天要記下來 —— 少掉一大段只看「幾格」是看不出來的。"""
    weeks = [(dt.date(2026, 1, 5), {0: ["10:00-18:30"] * 7})]
    res = shift_svc.import_shifts(db, period, _weekly_book(people, weeks),
                                  "一月班表.xlsx")
    assert res.days == {dt.date(2026, 1, 5) + dt.timedelta(d) for d in range(7)}


def test_import_with_no_matching_month_says_why(db, period, people):
    """整份檔案都是別的月份 —— 要直接報錯，不能靜靜匯 0 格。"""
    weeks = [(dt.date(2026, 5, 4), {0: ["10:00-18:30"] * 7})]
    with pytest.raises(ValueError, match="月份"):
        shift_svc.import_shifts(db, period, _weekly_book(people, weeks),
                                "五月班表.xlsx")


# ═══════════════════════════════════════════════════════════════════
#  ③ 政策設定的範圍
# ═══════════════════════════════════════════════════════════════════

def test_zero_round_minutes_is_rejected():
    """班別取整分鐘是除數，填 0 會讓出勤相關的每一頁都當掉。"""
    assert policy_svc.range_problem("shift_round_minutes", 0)
    assert policy_svc.range_problem("shift_round_minutes", -15)
    assert policy_svc.range_problem("shift_round_minutes", 90)
    assert policy_svc.range_problem("shift_round_minutes", 15) is None


def test_other_policy_ranges():
    assert policy_svc.range_problem("no_break_start_hour", 24)
    assert policy_svc.range_problem("no_break_start_hour", 15) is None
    assert policy_svc.range_problem("late_grace_minutes", -1)
    assert policy_svc.range_problem("late_grace_minutes", 0) is None
    assert policy_svc.range_problem("mileage_per_km", -1)
    assert policy_svc.range_problem("mileage_per_km", 3) is None
    assert policy_svc.range_problem("late_affects_attendance_bonus", 2)


def test_range_problem_names_the_setting():
    msg = policy_svc.range_problem("shift_round_minutes", 0)
    assert "班別取整分鐘" in msg and "1" in msg and "60" in msg


def test_every_default_is_inside_its_own_limit():
    """預設值自己不能違反自己的範圍。"""
    for key, value, _label, _note in policy_svc.DEFAULTS:
        assert policy_svc.range_problem(key, value) is None, key


# ═══════════════════════════════════════════════════════════════════
#  ② 鎖定的期間不能再改
# ═══════════════════════════════════════════════════════════════════
#
# 這幾支是路由層的洞：服務層（payroll.run）有擋，但畫面上這幾個按鈕
# 直接操作資料庫，完全沒有經過服務層。沒有 httpx 就沒辦法用 TestClient，
# 所以直接呼叫路由函式，餵一個最小的 Request 替身。

class _Req:
    """只提供 flash 需要的 session 和表單內容。"""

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


@pytest.fixture
def locked(db):
    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=2026, month=3, rate_set_id=rs.id, revenue=Decimal(100000),
                  locked=True)
    db.add(p)
    db.flush()
    return p


@pytest.fixture
def worker(db):
    e = Employee(code="L001", name="鎖定測試", employment_type="計時",
                 hourly_rate=Decimal(200), hours_per_day=8, days_per_week=5,
                 hired_on=dt.date(2025, 1, 1))
    db.add(e)
    db.flush()
    return e


def test_locked_period_rejects_revenue_edit(db, locked):
    from app.routers import month as month_router
    req = _Req(revenue=999999, bad_reviews=5, target_divisor=3)
    _run(month_router.save(locked.id, req, db))

    db.refresh(locked)
    assert locked.revenue == Decimal(100000), "鎖定後營業額不該被改掉"
    assert any("鎖定" in t for t in req.flashes)


def test_locked_period_rejects_leave_delete(db, locked, worker):
    from app.routers import month as month_router
    lt = db.scalars(select(LeaveType)).first()
    rec = LeaveRecord(period_id=locked.id, employee_id=worker.id,
                      leave_type_id=lt.id, leave_date=dt.date(2026, 3, 2),
                      minutes=480, full_day=True)
    db.add(rec)
    db.flush()

    req = _Req()
    month_router.leave_delete(locked.id, rec.id, req, db)
    assert db.get(LeaveRecord, rec.id) is not None, "鎖定後不該刪得掉"
    assert any("鎖定" in t for t in req.flashes)


def test_locked_period_rejects_adjustment_delete(db, locked, worker):
    from app.routers import month as month_router
    adj = Adjustment(period_id=locked.id, employee_id=worker.id,
                     kind="其他津貼", amount=Decimal(500))
    db.add(adj)
    db.flush()

    req = _Req()
    month_router.adjustment_delete(locked.id, adj.id, req, db)
    assert db.get(Adjustment, adj.id) is not None
    assert any("鎖定" in t for t in req.flashes)


def test_cannot_delete_another_periods_leave(db, locked, worker):
    """只認 id 會讓這個月的畫面刪得掉別的月份的紀錄。"""
    from app.routers import month as month_router
    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    other = PayPeriod(year=2026, month=4, rate_set_id=rs.id)
    db.add(other)
    db.flush()
    lt = db.scalars(select(LeaveType)).first()
    rec = LeaveRecord(period_id=other.id, employee_id=worker.id,
                      leave_type_id=lt.id, leave_date=dt.date(2026, 4, 2),
                      minutes=480, full_day=True)
    adj = Adjustment(period_id=other.id, employee_id=worker.id,
                     kind="其他津貼", amount=Decimal(500))
    db.add_all([rec, adj])
    db.flush()

    open_period = PayPeriod(year=2026, month=5, rate_set_id=rs.id)
    db.add(open_period)
    db.flush()

    month_router.leave_delete(open_period.id, rec.id, _Req(), db)
    month_router.adjustment_delete(open_period.id, adj.id, _Req(), db)
    assert db.get(LeaveRecord, rec.id) is not None, "不能跨月刪請假"
    assert db.get(Adjustment, adj.id) is not None, "不能跨月刪加扣款"


def test_locked_period_rejects_supplement_payment_edit(db, locked):
    from app.models import SupplementPayment
    from app.routers import payroll as payroll_router
    rec = SupplementPayment(period_id=locked.id, paid=Decimal(1000))
    db.add(rec)
    db.flush()

    req = _Req(paid=88888, paid_date="2026-03-10", note="改改看")
    _run(payroll_router.supplement_save(locked.id, req, db))

    db.refresh(rec)
    assert rec.paid == Decimal(1000), "鎖定後補充保費繳款金額不該被改掉"
    assert any("鎖定" in t for t in req.flashes)


def test_open_period_still_works(db, worker):
    """守門不能擋到沒鎖定的月份。"""
    from app.routers import month as month_router
    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=2026, month=6, rate_set_id=rs.id)
    db.add(p)
    db.flush()
    adj = Adjustment(period_id=p.id, employee_id=worker.id,
                     kind="其他津貼", amount=Decimal(500))
    db.add(adj)
    db.flush()
    adj_id = adj.id

    req = _Req(revenue=250000, bad_reviews=1, target_divisor=2)
    _run(month_router.save(p.id, req, db))
    assert p.revenue == Decimal(250000)

    month_router.adjustment_delete(p.id, adj_id, _Req(), db)
    assert db.get(Adjustment, adj_id) is None


def test_cannot_touch_a_locked_periods_attendance_from_another_month(db, locked,
                                                                    worker):
    """鎖定的月份，不能從別的月份的網址繞過去改。

    出勤那三支路由原本只用 day_id 撈資料：網址上的 pid 有檢查鎖定，
    但改到的根本不是那個月的那一天。
    """
    from app.models import AttendanceDay
    from app.routers import month as month_router

    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    open_period = PayPeriod(year=2026, month=9, rate_set_id=rs.id)
    db.add(open_period)
    db.flush()

    day = AttendanceDay(period_id=locked.id, employee_id=worker.id,
                        work_date=dt.date(2026, 3, 4), day_type="工作日",
                        shift_in=dt.time(10), shift_out=dt.time(18, 30))
    db.add(day)
    db.flush()

    # ① 直接改班表
    req = _Req(day_type="工作日", shift_in="11:00", shift_out="18:30")
    _run(month_router.attendance_edit(open_period.id, day.id, req, db))
    db.refresh(day)
    assert day.shift_in == dt.time(10), "鎖定月份的班別不該被別的月份改掉"
    assert not day.manual

    # ② 把休息交回自動
    day.break_manual = True
    db.flush()
    month_router.attendance_break_auto(open_period.id, day.id, _Req(), db)
    db.refresh(day)
    assert day.break_manual is True

    # ③ 還原整列
    day.manual = True
    db.flush()
    month_router.attendance_reset(open_period.id, day.id, _Req(), db)
    db.refresh(day)
    assert day.manual is True


def test_attendance_edit_still_works_in_its_own_period(db, worker):
    """守門不能擋到正常操作：同一個月份的那一天要改得動。"""
    from app.models import AttendanceDay
    from app.routers import month as month_router

    rs = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=2026, month=10, rate_set_id=rs.id)
    db.add(p)
    db.flush()
    day = AttendanceDay(period_id=p.id, employee_id=worker.id,
                        work_date=dt.date(2026, 10, 5), day_type="工作日",
                        shift_in=dt.time(10), shift_out=dt.time(18, 30))
    db.add(day)
    db.flush()

    req = _Req(day_type="工作日", shift_in="11:00", shift_out="18:30")
    _run(month_router.attendance_edit(p.id, day.id, req, db))
    db.refresh(day)
    assert day.shift_in == dt.time(11), "自己月份的那一天要改得動"
