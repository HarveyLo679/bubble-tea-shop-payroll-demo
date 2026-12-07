# -*- coding: utf-8 -*-
"""2026-09-07 主管回報的問題：

  ① 只填備註也會把整列凍結成「手改」，之後班表怎麼改都進不來
  ② 出勤表上的數字是舊的，畫面卻沒有任何提示（規則改了看起來像沒修）
  ③ 休息那一格手動填過就永遠不再重算，舊數字一直卡著
  ④ 出勤表根本沒有「還原」按鈕，說明裡卻叫人去按
  ⑤ 匯入班表：只讀活頁簿裡被選取的那一頁、跨月那一週讀不到、
     表頭日期加了註記就跳過、班表寫暱稱對不到人
"""
from __future__ import annotations

import datetime as dt
import io
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import (AttendanceDay, Employee, PayPeriod, PunchRecord,
                        RateSet, WorkShift)
from app.services import attendance as att
from app.services import shifts as shift_svc

T = dt.time
DAY = dt.date(2026, 7, 15)


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def period(db):
    rates = db.scalars(select(RateSet).order_by(RateSet.year.desc())).first()
    p = PayPeriod(year=2026, month=7, rate_set_id=rates.id)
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
#  ① 備註不該凍結整列
# ═══════════════════════════════════════════════════════════════════

def _form(day, **over):
    """模擬出勤表那一列送出來的表單（值都和畫面上一樣）。"""
    hm = lambda t: t.strftime("%H:%M") if t else ""
    data = {"day_type": day.day_type,
            "punch_in": hm(day.punch_in), "punch_out": hm(day.punch_out),
            "punch_in2": hm(day.punch_in2), "punch_out2": hm(day.punch_out2),
            "shift_in": hm(day.shift_in), "shift_out": hm(day.shift_out),
            "shift_in2": hm(day.shift_in2), "shift_out2": hm(day.shift_out2),
            "break_minutes": str(day.break_minutes),
            "extra_minutes": str(day.extra_minutes or ""),
            "note": day.note or ""}
    data.update(over)
    return data


def _save(client_db, pid, day, **over):
    """直接呼叫路由的邏輯（不經過 HTTP），回傳存完之後的那一列。"""
    import asyncio

    from starlette.datastructures import FormData

    from app.routers import month as month_router

    class _Req:
        def __init__(self, data):
            self._d = FormData(list(data.items()))
            self.session = {}

        async def form(self):
            return self._d

        @property
        def scope(self):
            return {"session": self.session}

    req = _Req(_form(day, **over))
    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        month_router.attendance_edit(pid, day.id, req, client_db))
    return day


def test_editing_only_the_note_does_not_freeze_the_row(db, period):
    """只補一句備註，不該讓刷卡和班表永久凍結。"""
    e = _emp(db, "MN01")
    db.add(WorkShift(employee_id=e.id, work_date=DAY, start_time=T(10),
                     end_time=T(18, 30), source="排班表"))
    db.add(PunchRecord(period_id=period.id, employee_id=e.id,
                       employee_code=e.code, work_date=DAY,
                       punch_in=T(10), punch_out=T(18, 30)))
    db.flush()
    att.rebuild_attendance(db, period)
    row = db.scalars(select(AttendanceDay)).first()
    assert row.manual is False

    _save(db, period.id, row, note="今天收店比較晚")
    assert row.note == "今天收店比較晚"
    assert row.manual is False, "只改備註不該變成手改"

    # 之後班表改成兩頭班，重新核算要吃得到
    s = db.scalars(select(WorkShift)).first()
    s.start_time2, s.end_time2 = T(19, 30), T(22)
    db.flush()
    db.add(PunchRecord(period_id=period.id, employee_id=e.id,
                       employee_code=e.code, work_date=DAY,
                       punch_in=T(19, 30), punch_out=T(22)))
    db.flush()
    att.rebuild_attendance(db, period)
    assert (row.shift_in2, row.shift_out2) == (T(19, 30), T(22))
    assert row.note == "今天收店比較晚", "備註不會被重新核算洗掉"


def test_changing_a_time_still_freezes_the_row(db, period):
    """真的改了刷卡時間，那才是手改 —— 這條不能因為上面那個修正而失效。"""
    e = _emp(db, "MN02")
    db.add(PunchRecord(period_id=period.id, employee_id=e.id,
                       employee_code=e.code, work_date=DAY,
                       punch_in=T(10), punch_out=T(18, 30)))
    db.flush()
    att.rebuild_attendance(db, period)
    row = db.scalars(select(AttendanceDay)).first()

    _save(db, period.id, row, punch_out="19:00")
    assert row.manual is True
    assert row.punch_out == T(19, 0)
    att.rebuild_attendance(db, period)
    assert row.punch_out == T(19, 0), "手改過的刷卡時間不能被打卡檔蓋回去"


def test_changing_only_the_break_marks_the_break_not_the_row(db, period):
    e = _emp(db, "MN03")
    db.add(PunchRecord(period_id=period.id, employee_id=e.id,
                       employee_code=e.code, work_date=DAY,
                       punch_in=T(10), punch_out=T(18, 30)))
    db.flush()
    att.rebuild_attendance(db, period)
    row = db.scalars(select(AttendanceDay)).first()

    _save(db, period.id, row, break_minutes="45")
    assert row.break_manual is True
    assert row.break_minutes == 45
    assert row.manual is False, "只改休息不該連刷卡和班表一起凍結"


# ═══════════════════════════════════════════════════════════════════
#  ②③ 舊數字要看得出來，而且要能改回自動
# ═══════════════════════════════════════════════════════════════════

def test_check_days_spots_numbers_left_over_from_an_old_rule(db, period):
    """崔采翊那三天：休息卡 31 分被舊規則扣了 60，畫面要標「待重算」。"""
    e = _emp(db, "MN04")
    db.add(WorkShift(employee_id=e.id, work_date=DAY, start_time=T(9),
                     end_time=T(16, 30), source="排班表"))
    for a, b in ((T(9), T(12, 30)), (T(13, 1), T(16, 30))):   # 休息 31 分
        db.add(PunchRecord(period_id=period.id, employee_id=e.id,
                           employee_code=e.code, work_date=DAY,
                           punch_in=a, punch_out=b))
    db.flush()
    att.rebuild_attendance(db, period)
    row = db.scalars(select(AttendanceDay)).first()
    assert att.check_days(db, period) == {}, "剛核算完不該有任何待重算"

    # 把舊規則的結果塞回去（休息 60、時數 6.5）
    row.break_minutes, row.actual_hours = 60, 6.5
    db.flush()
    checks = att.check_days(db, period)
    assert checks[row.id].stale is True
    assert checks[row.id].break_differs is False, "這一格不是手動填的"


def test_check_days_spots_a_frozen_manual_break(db, period):
    """羅家澤那一天：休息 131 是舊版把「不在店」當休息存下來的。"""
    e = _emp(db, "MN05", per_minute_pay=True)
    for a, b in ((T(9, 27), T(14, 48)), (T(16, 59), T(23, 8))):
        db.add(PunchRecord(period_id=period.id, employee_id=e.id,
                           employee_code=e.code, work_date=DAY,
                           punch_in=a, punch_out=b))
    db.flush()
    att.rebuild_attendance(db, period)
    row = db.scalars(select(AttendanceDay)).first()
    assert row.break_minutes == 30, "特殊人員一天最多 30 分"

    row.break_minutes, row.break_manual = 131, True
    att.recalc_day(row, e, 15, att.gaps_for(db, row), 15)
    db.flush()
    assert row.actual_hours == 9.32, "和主管截圖上的數字一樣"

    chk = att.check_days(db, period)[row.id]
    assert (chk.manual_break, chk.auto_break) == (131, 30)
    assert chk.break_differs is True

    # 改回自動之後就對了
    row.break_manual = False
    att.recalc_day(row, e, 15, att.gaps_for(db, row), 15)
    assert row.break_minutes == 30
    assert row.actual_hours == 11.0
    assert att.check_days(db, period) == {}


# ═══════════════════════════════════════════════════════════════════
#  ⑤ 匯入班表
# ═══════════════════════════════════════════════════════════════════

def _book(sheets: dict[str, list[list]], active: str) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    wb.active = wb.sheetnames.index(active)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_import_reads_every_sheet_not_just_the_selected_one(db, period):
    """一整年一個活頁簿。以前只讀 wb.active，存檔時停在一月就整份匯不進去。"""
    e = _emp(db, "MN06")
    book = _book({
        "2026.01": [["編號", "日期", dt.date(2026, 1, 5), dt.date(2026, 1, 6)],
                    ["", "", "一", "二"],
                    ["1", e.name, "9:00-15:00", "休"]],
        "2026.07": [["編號", "日期", dt.date(2026, 7, 6), dt.date(2026, 7, 7)],
                    ["", "", "一", "二"],
                    ["1", e.name, "10:00-18:30", "休"]],
    }, active="2026.01")
    res = shift_svc.import_shifts(db, period, book, "整年班表.xlsx")
    assert res.matched_employees == 1
    s = db.scalars(select(WorkShift)).first()
    assert (s.work_date, s.start_time, s.end_time) == \
        (dt.date(2026, 7, 6), T(10), T(18, 30))


def test_import_picks_up_days_that_live_on_a_neighbouring_month_sheet(db, period):
    """一週跨月：7/1–7/5 排在六月那一頁，以前七月怎麼匯都匯不到。"""
    e = _emp(db, "MN07")
    book = _book({
        "2026.06": [["編號", "日期", dt.date(2026, 6, 30), dt.date(2026, 7, 3),
                     dt.date(2026, 7, 4)],
                    ["", "", "二", "五", "六"],
                    ["1", e.name, "休", "16:00-22:30", "9:30-16:30"]],
        "2026.07": [["編號", "日期", dt.date(2026, 7, 6), dt.date(2026, 7, 7)],
                    ["", "", "一", "二"],
                    ["1", e.name, "10:00-18:30", "休"]],
    }, active="2026.07")
    shift_svc.import_shifts(db, period, book, "班表.xlsx")
    got = {s.work_date.day: (s.start_time, s.end_time)
           for s in db.scalars(select(WorkShift)).all()}
    assert got[3] == (T(16), T(22, 30))
    assert got[4] == (T(9, 30), T(16, 30))
    assert got[6] == (T(10), T(18, 30))
    assert 30 not in got, "六月那幾天不屬於這一期，不能收進來"


def test_import_understands_a_date_header_with_a_note(db, period):
    """表頭寫「7月13日(14:30萬安演習)」，那一天全店的班以前都會消失。"""
    e = _emp(db, "MN08")
    book = _book({"七月": [["編號", "日期", "7月13日(14:30萬安演習)", "7/14"],
                          ["", "", "一", "二"],
                          ["1", e.name, "10:00-18:30", "休"]]}, active="七月")
    shift_svc.import_shifts(db, period, book, "班表.xlsx")
    got = [s.work_date.day for s in db.scalars(select(WorkShift)).all()]
    assert got == [13]


def test_import_matches_people_by_nickname(db, period):
    """班表上寫的是平常叫的稱呼，不是名冊上的全名。"""
    e = _emp(db, "MN09")
    e.nickname = "阿明哥"
    db.flush()
    book = _book({"七月": [["編號", "日期", dt.date(2026, 7, 6),
                          dt.date(2026, 7, 7)],
                          ["", "", "一", "二"],
                          ["1", "阿明哥", "9:00-15:00", "休"],
                          ["2", "查無此人", "10:00-16:00", "休"]]}, active="七月")
    res = shift_svc.import_shifts(db, period, book, "班表.xlsx")
    assert res.matched_employees == 1
    assert any("查無此人" in u for u in res.unknown)
    s = db.scalars(select(WorkShift)).first()
    assert (s.employee_id, s.start_time) == (e.id, T(9))


def test_time_cells_are_not_mistaken_for_dates(db, period):
    """「10:00」不是日期。字元類別寫成 [/-月] 會把冒號一起吃進去。"""
    for cell in ("10:00", "18:30", "9:05"):
        assert shift_svc._looks_like_day(cell) is False
    for cell in ("8/13", "8月13日", "8月13日(萬安)", "2026-07-02", "31"):
        assert shift_svc._looks_like_day(cell) is True
