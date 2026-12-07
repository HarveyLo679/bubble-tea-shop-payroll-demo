# -*- coding: utf-8 -*-
"""排班表：網格存檔、Excel／CSV 匯入匯出。"""
from __future__ import annotations

import datetime as dt
import io
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Employee, PayPeriod, RateSet, ShiftTemplate, WorkShift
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
    p = PayPeriod(year=2026, month=7, rate_set_id=rs.id)
    db.add(p)
    db.flush()
    shift_svc.ensure_defaults(db)
    return p


@pytest.fixture
def people(db):
    out = []
    for i, code in enumerate(("S001", "S002")):
        e = Employee(code=code, name=f"排班測試{i}", employment_type="計時",
                     hourly_rate=Decimal(200), hours_per_day=8, days_per_week=5,
                     hired_on=dt.date(2025, 1, 1))
        db.add(e)
        out.append(e)
    db.flush()
    return out


def _tpl(db, name):
    return db.scalars(select(ShiftTemplate).where(ShiftTemplate.name == name)).first()


# ═══════════════════════════════════════════════════════════════════
#  格子解析
# ═══════════════════════════════════════════════════════════════════

def test_parse_cell_understands_templates_times_and_days_off(db, period):
    tpl = {t.name: t for t in shift_svc.templates(db)}
    mid = tpl["中班"]

    assert shift_svc.parse_cell("中班", tpl) == [(mid.start_time, mid.end_time)]
    assert shift_svc.parse_cell("10:00-18:30", tpl) == [(dt.time(10), dt.time(18, 30))]
    assert shift_svc.parse_cell("10:00~18:30", tpl) == [(dt.time(10), dt.time(18, 30))]
    assert shift_svc.parse_cell("10:00 到 18:30", tpl) == [(dt.time(10), dt.time(18, 30))]
    assert shift_svc.parse_cell("早班 09:30-15:00", tpl) == [(dt.time(9, 30), dt.time(15))]

    for off in ("", "休", "公休", "-", "OFF", None):
        assert shift_svc.parse_cell(off, tpl) == []
    assert shift_svc.parse_cell("10:00", tpl) == [], "只有上班時間無法判斷，當成沒排"


# ═══════════════════════════════════════════════════════════════════
#  網格存檔
# ═══════════════════════════════════════════════════════════════════

def test_save_grid_adds_updates_and_removes(db, period, people):
    a, _b = people
    mid, night = _tpl(db, "中班"), _tpl(db, "晚班")
    d1, d2 = dt.date(2026, 7, 1), dt.date(2026, 7, 2)

    r = shift_svc.save_grid(db, period, {
        (a.id, d1): [(mid.start_time, mid.end_time)],
        (a.id, d2): [(mid.start_time, mid.end_time)]})
    assert (r.added, r.updated, r.removed) == (2, 0, 0)

    r = shift_svc.save_grid(db, period, {
        (a.id, d1): [(night.start_time, night.end_time)],   # 改班
        (a.id, d2): []})                                    # 改休
    assert (r.added, r.updated, r.removed) == (0, 1, 1)

    left = db.scalars(select(WorkShift)
                      .where(WorkShift.employee_id == a.id)).all()
    assert len(left) == 1
    assert left[0].start_time == night.start_time


def test_save_grid_only_touches_cells_it_was_given(db, period, people):
    """部分匯入（例如只上傳下半個月）不能把沒送上來的日子清掉。"""
    a, _b = people
    mid = _tpl(db, "中班")
    shift_svc.save_grid(db, period, {
        (a.id, dt.date(2026, 7, d)): [(mid.start_time, mid.end_time)]
        for d in (1, 2, 20)})
    assert len(db.scalars(select(WorkShift)).all()) == 3

    shift_svc.save_grid(db, period, {(a.id, dt.date(2026, 7, 20)): []})
    days = sorted(s.work_date.day for s in db.scalars(select(WorkShift)).all())
    assert days == [1, 2], "只清掉 20 號，1、2 號要留著"


# ═══════════════════════════════════════════════════════════════════
#  匯入：網格式
# ═══════════════════════════════════════════════════════════════════

def _csv(rows) -> bytes:
    return "\n".join(",".join(str(c) for c in r) for r in rows).encode("utf-8")


def test_import_wide_grid(db, period, people):
    a, b = people
    content = _csv([
        ["員工編號", "姓名", 1, 2, 3, 4, 5],
        [a.code, a.name, "中班", "休", "10:00-14:00", "", "早班"],
        [b.code, b.name, "晚班", "晚班", "休", "中班", ""],
    ])
    res = shift_svc.import_shifts(db, period, content, "排班.csv")

    assert res.matched_employees == 2
    assert not res.unknown
    got = {(s.employee_id, s.work_date.day): (s.start_time, s.end_time)
           for s in db.scalars(select(WorkShift)).all()}
    mid, early, night = _tpl(db, "中班"), _tpl(db, "早班"), _tpl(db, "晚班")
    assert got[(a.id, 1)] == (mid.start_time, mid.end_time)
    assert (a.id, 2) not in got                       # 休
    assert got[(a.id, 3)] == (dt.time(10), dt.time(14))
    assert (a.id, 4) not in got                       # 空白
    assert got[(a.id, 5)] == (early.start_time, early.end_time)
    assert got[(b.id, 2)] == (night.start_time, night.end_time)


def test_import_matches_by_name_when_code_missing(db, period, people):
    a, _b = people
    content = _csv([["姓名", "備註", 1, 2, 3], [a.name, "", "中班", "中班", "中班"]])
    res = shift_svc.import_shifts(db, period, content, "排班.csv")
    assert res.matched_employees == 1
    assert len(db.scalars(select(WorkShift)).all()) == 3


def test_import_reports_unknown_employees(db, period, people):
    content = _csv([["員工編號", "姓名", 1, 2, 3],
                    ["X999", "查無此人", "中班", "中班", "中班"]])
    res = shift_svc.import_shifts(db, period, content, "排班.csv")
    assert res.matched_employees == 0
    assert any("X999" in u for u in res.unknown)
    assert not db.scalars(select(WorkShift)).all()


def test_import_ignores_other_months(db, period, people):
    """表頭寫 8/1 這種其他月份的日期要略過，不能排到錯的月。"""
    a, _b = people
    content = _csv([["員工編號", "姓名", "7/1", "8/1", "7/3"],
                    [a.code, a.name, "中班", "中班", "中班"]])
    shift_svc.import_shifts(db, period, content, "排班.csv")
    days = sorted(s.work_date.day for s in db.scalars(select(WorkShift)).all())
    assert days == [1, 3]


def test_import_rejects_a_file_that_is_not_a_roster(db, period, people):
    content = _csv([["這是", "別的東西"], ["a", "b"]])
    with pytest.raises(ValueError, match="看不出這是排班表"):
        shift_svc.import_shifts(db, period, content, "亂七八糟.csv")


# ═══════════════════════════════════════════════════════════════════
#  匯入：逐列式
# ═══════════════════════════════════════════════════════════════════

def test_import_long_format(db, period, people):
    a, b = people
    content = _csv([
        ["員工編號", "日期", "上班", "下班"],
        [a.code, "2026-07-02", "10:00", "18:30"],
        [b.code, "2026-07-02", "17:00", "22:30"],
        [a.code, "2026-07-03", "休", ""],
    ])
    res = shift_svc.import_shifts(db, period, content, "排班.csv")
    assert res.matched_employees == 2
    got = {(s.employee_id, s.work_date.day): (s.start_time, s.end_time)
           for s in db.scalars(select(WorkShift)).all()}
    assert got[(a.id, 2)] == (dt.time(10), dt.time(18, 30))
    assert got[(b.id, 2)] == (dt.time(17), dt.time(22, 30))
    assert (a.id, 3) not in got


# ═══════════════════════════════════════════════════════════════════
#  匯出 → 改 → 匯入
# ═══════════════════════════════════════════════════════════════════

def test_export_import_round_trip(db, period, people):
    """匯出的 Excel 直接傳回來，排班要一模一樣。"""
    a, b = people
    mid, night = _tpl(db, "中班"), _tpl(db, "晚班")
    original = {
        (a.id, dt.date(2026, 7, 1)): [(mid.start_time, mid.end_time)],
        (a.id, dt.date(2026, 7, 15)): [(dt.time(11), dt.time(16, 30))],  # 自訂時間
        (b.id, dt.date(2026, 7, 15)): [(night.start_time, night.end_time)],
        # 兩頭班也要能匯出去、原封不動匯回來
        (b.id, dt.date(2026, 7, 20)): [(dt.time(10), dt.time(13, 30)),
                                       (dt.time(17), dt.time(22, 30))],
    }
    shift_svc.save_grid(db, period, original)

    book = shift_svc.export_book(db, period, [a, b])
    assert book[:2] == b"PK", "應該是一個 xlsx"

    # 全部清掉再從匯出的檔案還原
    for s in db.scalars(select(WorkShift)).all():
        db.delete(s)
    db.flush()
    assert not db.scalars(select(WorkShift)).all()

    res = shift_svc.import_shifts(db, period, book, "排班表.xlsx")
    assert res.matched_employees == 2
    restored = {(s.employee_id, s.work_date):
                [(s.start_time, s.end_time)] +
                ([(s.start_time2, s.end_time2)] if s.start_time2 else [])
                for s in db.scalars(select(WorkShift)).all()}
    assert restored == original


def test_export_is_readable_when_nothing_scheduled(db, period, people):
    book = shift_svc.export_book(db, period, people)
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(book)).active
    assert ws.cell(4, 1).value == "員工編號"
    assert ws.cell(4, 3).value == 1          # 7/1
    assert ws.cell(5, 3).value == "三"       # 2026-07-01 是星期三
    assert ws.cell(6, 1).value == people[0].code


# ═══════════════════════════════════════════════════════════════════
#  排班會影響出勤核算
# ═══════════════════════════════════════════════════════════════════

def test_scheduled_shift_drives_lateness(db, period, people):
    """排了 10:00 的班，10:20 打卡就是遲到 20 分（不再被取整推定成 10:30）。"""
    from app.models import PunchRecord
    from app.services import attendance as att
    a, _b = people
    day = dt.date(2026, 7, 6)
    mid = _tpl(db, "中班")
    shift_svc.save_grid(db, period, {(a.id, day): [(mid.start_time, mid.end_time)]})
    db.add(PunchRecord(period_id=period.id, employee_id=a.id, employee_code=a.code,
                       work_date=day, punch_in=dt.time(10, 20),
                       punch_out=dt.time(18, 30)))
    db.flush()
    att.rebuild_attendance(db, period)

    from app.models import AttendanceDay
    row = db.scalars(select(AttendanceDay)
                     .where(AttendanceDay.period_id == period.id)).first()
    assert row.shift_source == "排班表"
    assert row.late_minutes == 20


# ═══════════════════════════════════════════════════════════════════
#  主管實際在用的格式：一週一塊、上下堆疊
#
#  2026-08-22 拿到 202607班表.xlsx 才發現整份匯不進來（0 筆）。
#  這裡用同樣結構的假資料守著，真檔案有員工姓名，不進版控。
# ═══════════════════════════════════════════════════════════════════

def _weekly_book(people, weeks, *, id_col=True):
    """做一份「一週一塊」的 xlsx。

    weeks = [(第一天, {員工index: [七天的格子]}), …]
    id_col=True 時第一欄是流水號 1、2、3（不是員工編號），
    姓名在第二欄 —— 主管的範本就長這樣。
    """
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    for first_day, rows_by_emp in weeks:
        head = ["編號", "日期"]
        wd = ["", ""]
        for d in range(7):
            head += [first_day + dt.timedelta(days=d), ""]   # 日期橫跨兩欄
            wd += ["一二三四五六日"[(first_day + dt.timedelta(days=d)).weekday()], ""]
        ws.append(head)
        ws.append(wd)
        for i, e in enumerate(people):
            row = [i + 1 if id_col else e.code, e.name]
            for cell in rows_by_emp.get(i, ["休"] * 7):
                row += [cell, ""]
            ws.append(row)
        ws.append([])                                        # 塊與塊之間的空白列
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_import_weekly_blocks_stacked_in_one_sheet(db, period, people):
    """一個工作表裡四塊週表，每塊各有自己的日期表頭 —— 四塊都要吃進來。"""
    weeks = []
    for w, first in enumerate((dt.date(2026, 7, 6), dt.date(2026, 7, 13),
                               dt.date(2026, 7, 20), dt.date(2026, 7, 27))):
        weeks.append((first, {
            0: ["10:00-15:30", "休", "9:30-16:30", "休",
                "10:00-14:00", "休", "11:00-14:00"],
            1: ["休", "14:00-22:30", "休", "16:30-22:30",
                "休", "17:30-22:30", "休"],
        }))
    res = shift_svc.import_shifts(db, period, _weekly_book(people, weeks), "班表.xlsx")

    assert res.matched_employees == 2
    assert res.unknown == set(), "星期那一列不該被當成查無此人"
    grid = shift_svc.load_grid(db, period)
    # 每人每週 4 天有班 × 4 週；最後一塊 7/27 起有兩天落在 8 月
    assert grid[(people[0].id, dt.date(2026, 7, 6))].start_time == dt.time(10, 0)
    assert grid[(people[0].id, dt.date(2026, 7, 8))].end_time == dt.time(16, 30)
    assert grid[(people[1].id, dt.date(2026, 7, 14))].start_time == dt.time(14, 0)
    assert grid[(people[1].id, dt.date(2026, 7, 25))].start_time == dt.time(17, 30)
    assert (people[0].id, dt.date(2026, 7, 7)) not in grid, "休 不該產生班表"


def test_weekly_blocks_do_not_leak_into_the_next_month(db, period, people):
    """最後一塊會跨到下個月（7/27 那一週含 8/1、8/2），那幾天不能匯進 7 月。"""
    weeks = [(dt.date(2026, 7, 27), {0: ["10:00-18:00"] * 7})]
    shift_svc.import_shifts(db, period, _weekly_book(people, weeks), "班表.xlsx")

    grid = shift_svc.load_grid(db, period)
    assert (people[0].id, dt.date(2026, 7, 31)) in grid
    assert all(d.month == 7 for _, d in grid), "8 月的日期不該出現在 7 月的排班裡"


def test_sequence_number_column_is_not_mistaken_for_an_employee_code(db, period, people):
    """第一欄是流水號 1、2、3，不是員工編號 —— 要靠第二欄的姓名對人。

    主管的範本把「日期」這兩個字寫在姓名欄上面，舊版因此把整張網格
    誤判成逐列式，拿「編號」欄當員工、「日期」欄當日期，一筆都進不來。
    """
    weeks = [(dt.date(2026, 7, 6), {0: ["9:00-17:00"] + ["休"] * 6})]
    res = shift_svc.import_shifts(db, period, _weekly_book(people, weeks, id_col=True),
                                  "班表.xlsx")
    assert res.matched_employees == 2
    assert res.unknown == set()
    grid = shift_svc.load_grid(db, period)
    assert grid[(people[0].id, dt.date(2026, 7, 6))].start_time == dt.time(9, 0)


def test_weekly_blocks_report_names_that_do_not_match(db, period, people):
    """姓名對不到人時要講清楚是誰，不要默默吞掉。"""
    weeks = [(dt.date(2026, 7, 6), {0: ["9:00-17:00"] * 7})]
    content = _weekly_book(people, weeks)
    db.delete(people[1])
    db.flush()

    res = shift_svc.import_shifts(db, period, content, "班表.xlsx")
    assert res.matched_employees == 1
    assert any("排班測試1" in u for u in res.unknown)


def test_trailing_tabs_and_spaces_in_cells_are_ignored(db, period):
    """主管的檔案裡有 "14:00-22:30\\t" 和 "11:30-13:30    " 這種格子。"""
    tpl = {t.name: t for t in shift_svc.templates(db)}
    assert shift_svc.parse_cell("14:00-22:30\t", tpl) == [(dt.time(14, 0), dt.time(22, 30))]
    assert shift_svc.parse_cell("11:30-13:30    ", tpl) == [(dt.time(11, 30), dt.time(13, 30))]
    assert shift_svc.parse_cell("  休  ", tpl) == []


# ═══════════════════════════════════════════════════════════════════
#  儲存排班不要把整月的「來源」洗掉（2026-09-15）
# ═══════════════════════════════════════════════════════════════════

def test_saving_the_grid_keeps_the_source_of_untouched_cells(db, period, people):
    """按一次「儲存排班」，沒被改到的格子要保留「匯入」。

    以前只要按存檔，整個月所有人的來源都會被寫成「人工」，排班被誤觸時
    完全查不出哪幾格是 Excel 匯進來的、哪幾格是在畫面上點出來的。
    """
    a, _b = people
    d1, d2 = dt.date(2026, 7, 1), dt.date(2026, 7, 2)
    shift_svc.save_grid(db, period, {
        (a.id, d1): [(dt.time(9, 30), dt.time(15))],
        (a.id, d2): [(dt.time(14), dt.time(22, 30))]}, source="匯入")
    assert {s.source for s in db.scalars(select(WorkShift)).all()} == {"匯入"}

    # 在畫面上只改了 7/2，7/1 原封不動送回來
    r = shift_svc.save_grid(db, period, {
        (a.id, d1): [(dt.time(9, 30), dt.time(15))],          # 沒動
        (a.id, d2): [(dt.time(17), dt.time(22, 30))]},        # 改了
        source="人工")
    assert (r.added, r.updated, r.removed) == (0, 1, 0), "只有一格真的變了"

    got = {s.work_date.day: s.source for s in db.scalars(select(WorkShift)).all()}
    assert got[1] == "匯入", "沒被改到的格子要保留原本的來源"
    assert got[2] == "人工", "真的被改的才標成人工"


def test_saving_an_untouched_grid_reports_no_change(db, period, people):
    """整張表原封不動送出去，就不該有任何變更（也就不會觸發重新核算）。"""
    a, _b = people
    cells = {(a.id, dt.date(2026, 7, d)): [(dt.time(14), dt.time(22, 30))]
             for d in (1, 2, 3)}
    shift_svc.save_grid(db, period, cells, source="匯入")
    r = shift_svc.save_grid(db, period, cells, source="人工")
    assert r.changed == 0
    assert {s.source for s in db.scalars(select(WorkShift)).all()} == {"匯入"}
