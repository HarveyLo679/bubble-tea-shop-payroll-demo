# -*- coding: utf-8 -*-
"""兩頭班（2 段班）：班表、打卡、時數、休息都要分兩段各自算。

主管回報的三件事，每一件都留一個測試守著：
  ① 班表一格寫兩段（11:30-13:30  16:30-22:30），系統只抓到第一段
  ② 第二段忘打下班卡時，沒有用班表的下班時間補
  ③ 兩段被併成一段連續上班去推算休息，一天多扣 30 分鐘
"""
from __future__ import annotations

import datetime as dt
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
    e = Employee(code=code, name=f"兩頭班{code}", **kw)
    db.add(e)
    db.flush()
    return e


def _shift(db, emp, day, a, b, a2=None, b2=None):
    db.add(WorkShift(employee_id=emp.id, work_date=day, start_time=a,
                     end_time=b, start_time2=a2, end_time2=b2, source="排班表"))
    db.flush()


def _punch(db, period, emp, day, a, b):
    db.add(PunchRecord(period_id=period.id, employee_id=emp.id,
                       employee_code=emp.code, work_date=day,
                       punch_in=a, punch_out=b))
    db.flush()


def _row(db, period) -> AttendanceDay:
    return db.scalars(select(AttendanceDay)
                      .where(AttendanceDay.period_id == period.id)).first()


# ═══════════════════════════════════════════════════════════════════
#  ① 班表：一格兩段要兩段都抓到
# ═══════════════════════════════════════════════════════════════════

def test_parse_cell_reads_both_segments(db):
    """主管的班表就是把兩段寫在同一格，中間一大串空白。"""
    tpl = {t.name: t for t in shift_svc.templates(db)}
    assert shift_svc.parse_cell("11:30-13:30                     16:30-22:30 ",
                                tpl) == [(T(11, 30), T(13, 30)),
                                         (T(16, 30), T(22, 30))]
    assert shift_svc.parse_cell("9:30-13:30 17:30-22:30", tpl) == \
        [(T(9, 30), T(13, 30)), (T(17, 30), T(22, 30))]
    # 落單的第三個時間無法判斷起訖，丟掉，不能讓它把第二段吃掉
    assert shift_svc.parse_cell("10:00-13:30 17:00", tpl) == \
        [(T(10), T(13, 30))]


def test_save_grid_keeps_the_second_segment(db, period):
    e = _emp(db, "SS01")
    shift_svc.save_grid(db, period, {
        (e.id, DAY): [(T(9, 30), T(13, 30)), (T(17, 30), T(22, 30))]})
    s = db.scalars(select(WorkShift)).first()
    assert (s.start_time, s.end_time) == (T(9, 30), T(13, 30))
    assert (s.start_time2, s.end_time2) == (T(17, 30), T(22, 30))
    # 改回單段班要把第二段清掉，不然會留著一段幽靈班
    shift_svc.save_grid(db, period, {(e.id, DAY): [(T(9, 30), T(13, 30))]})
    s = db.scalars(select(WorkShift)).first()
    assert (s.start_time2, s.end_time2) == (None, None)


def test_cell_text_round_trips_a_split_shift(db, period):
    """匯出的格子要能原封不動再匯回來 —— 不能寫成「早班 17:00-22:30」。"""
    e = _emp(db, "SS02")
    shift_svc.ensure_defaults(db)
    early = shift_svc.templates(db)[0]           # 早班 09:30-15:00
    shift_svc.save_grid(db, period, {
        (e.id, DAY): [(early.start_time, early.end_time), (T(17), T(22, 30))]})
    s = db.scalars(select(WorkShift)).first()
    label = {(t.start_time, t.end_time): t.name for t in shift_svc.templates(db)}
    text = shift_svc.cell_text(s, label)
    assert text == "09:30-15:00 17:00-22:30"
    assert shift_svc.parse_cell(text, {t.name: t for t in shift_svc.templates(db)}) \
        == [(early.start_time, early.end_time), (T(17), T(22, 30))]


def test_import_counts_split_cells(db, period):
    """週表匯入：兩頭班的格子要兩段都進來，並且回報有幾格。"""
    e = _emp(db, "SS03")
    rows = [["編號", "日期", "2026-07-15", "2026-07-16"],
            ["", "", "三", "四"],
            ["1", e.name, "9:30-13:30   17:30-22:30", "10:00-18:30"]]
    csv = "\n".join(",".join(f'"{c}"' for c in r) for r in rows).encode("utf-8")
    res = shift_svc.import_shifts(db, period, csv, "班表.csv")
    assert res.cells == 2 and res.split_cells == 1
    s = db.scalars(select(WorkShift)
                   .where(WorkShift.work_date == DAY)).first()
    assert (s.start_time, s.end_time) == (T(9, 30), T(13, 30))
    assert (s.start_time2, s.end_time2) == (T(17, 30), T(22, 30))


# ═══════════════════════════════════════════════════════════════════
#  ② 班表的下班時間要抓得到（含第二段忘打卡）
# ═══════════════════════════════════════════════════════════════════

def test_second_segment_shift_end_reaches_attendance(db, period):
    """出勤表的「班表迄2」要是 22:30，不是第一段的 13:30。"""
    e = _emp(db, "SS04")
    _shift(db, e, DAY, T(9, 30), T(13, 30), T(17, 30), T(22, 30))
    _punch(db, period, e, DAY, T(9, 28), T(13, 32))
    _punch(db, period, e, DAY, T(17, 29), T(22, 31))
    att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert (row.shift_in, row.shift_out) == (T(9, 30), T(13, 30))
    assert (row.shift_in2, row.shift_out2) == (T(17, 30), T(22, 30))
    assert (row.punch_in2, row.punch_out2) == (T(17, 29), T(22, 31))
    assert row.shift_source == "排班表"


def test_forgotten_punch_out_on_the_second_segment_uses_the_roster(db, period):
    """第二段只打了上班卡 —— 以前整段被丟掉，系統以為他中午就下班了。"""
    e = _emp(db, "SS05")
    _shift(db, e, DAY, T(10), T(13, 30), T(17), T(22, 30))
    _punch(db, period, e, DAY, T(10), T(13, 30))
    _punch(db, period, e, DAY, T(17), None)
    stats = att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert row.punch_out2 == T(22, 30), "要用班表的 22:30 補上"
    assert row.attendance_flag == "忘打卡"
    assert any("沒打下班卡" in w for w in stats["warnings"])
    # 3.5 小時 + 5.5 小時 = 9 小時（兩段都不到扣休息的門檻／晚班不扣）
    assert row.actual_hours == 9.0


def test_close_shift_grace_applies_to_the_second_segment(db, period):
    """收店寬限也要吃得到第二段 —— 班表迄只剩 13:30 的話這條永遠不會生效。"""
    e = _emp(db, "SS06")
    _shift(db, e, DAY, T(10), T(13, 30), T(17), T(22, 30))
    _punch(db, period, e, DAY, T(10), T(13, 30))
    _punch(db, period, e, DAY, T(17), T(22, 18))
    att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert row.effective_out == T(22, 30), "22:18 打卡算做到 22:30"
    assert row.early_leave_minutes == 0
    assert row.actual_hours == 9.0


def test_lateness_on_the_second_segment_is_counted(db, period):
    e = _emp(db, "SS07")
    _shift(db, e, DAY, T(10), T(13, 30), T(17), T(22, 30))
    _punch(db, period, e, DAY, T(10, 5), T(13, 30))
    _punch(db, period, e, DAY, T(17, 12), T(22, 30))
    att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert row.late_minutes == 5 + 12


def test_rostered_second_segment_with_no_punches_is_reported(db, period):
    """班表排了第二段卻完全沒打卡 —— 時數只算第一段，但要講出來。"""
    e = _emp(db, "SS08")
    _shift(db, e, DAY, T(10), T(13, 30), T(17), T(22, 30))
    _punch(db, period, e, DAY, T(10), T(13, 30))
    stats = att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert row.actual_hours == 3.5
    assert any("卻完全沒有打卡" in w for w in stats["warnings"])


# ═══════════════════════════════════════════════════════════════════
#  ③ 休息：兩段各自算，不能多扣 30 分鐘
# ═══════════════════════════════════════════════════════════════════

def test_split_shift_no_longer_deducts_two_breaks(db, period):
    """主管回報的案例：9:30-13:30 + 17:30-22:30 被扣了 60 分鐘休息。

    正確：第一段 4 小時不到門檻不扣、第二段下午 3 點後開始不扣 → 0 分。
    以前把兩段併成「在店 9 小時」去推算，扣了兩次 30 分。
    """
    e = _emp(db, "SS09")
    _shift(db, e, DAY, T(9, 30), T(13, 30), T(17, 30), T(22, 30))
    _punch(db, period, e, DAY, T(9, 28), T(13, 32))
    _punch(db, period, e, DAY, T(17, 29), T(22, 31))
    att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert row.break_minutes == 0
    assert row.actual_hours == 9.0
    assert row.normal_hours == 8.0 and row.ot_hours == 1.0


def test_morning_split_shift_still_deducts_one_break(db, period):
    """兩段都在下午 3 點前的話，該扣的那一次還是要扣，不能整個不扣。"""
    e = _emp(db, "SS10")
    _shift(db, e, DAY, T(8), T(13), T(14, 30), T(19))
    _punch(db, period, e, DAY, T(8), T(13))
    _punch(db, period, e, DAY, T(14, 30), T(19))
    att.rebuild_attendance(db, period)
    row = _row(db, period)
    # 第一段 5 小時 → 扣 30；第二段 4.5 小時、14:30 開始（未滿 15 點）→ 再扣 30
    assert row.break_minutes == 60
    assert row.actual_hours == 8.5


def test_per_minute_employee_still_capped_at_30_minutes_a_day(db, period):
    """每分鐘計薪的人一天最多扣 30 分 —— 兩段班不能變成扣兩次。"""
    e = _emp(db, "SS11", per_minute_pay=True)
    _punch(db, period, e, DAY, T(9), T(14))
    _punch(db, period, e, DAY, T(17), T(22))
    att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert row.break_minutes == 30
    assert row.late_minutes == 0 and row.early_leave_minutes == 0
    assert row.actual_hours == 9.5


def test_punched_break_inside_one_segment_still_works(db, period):
    """段內的休息卡（空檔 ≦ 60 分）照舊算，不會被當成分段。"""
    e = _emp(db, "SS12")
    _shift(db, e, DAY, T(10), T(19), T(20, 30), T(22))
    _punch(db, period, e, DAY, T(10), T(13, 44))
    _punch(db, period, e, DAY, T(14, 10), T(19))
    _punch(db, period, e, DAY, T(20, 30), T(22))
    att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert (row.punch_in, row.punch_out) == (T(10), T(19))
    assert (row.punch_in2, row.punch_out2) == (T(20, 30), T(22))
    # 第一段：打卡休息 26 分 → 進位成 30；第二段 20:30 開始（晚班）→ 0
    assert row.break_minutes == 30
    assert row.actual_hours == 10.0


def test_three_blocks_are_merged_into_two_with_a_warning(db, period):
    """三段以上通常是打卡機出狀況：併成兩段，中間空檔照舊不計薪。"""
    e = _emp(db, "SS13")
    _punch(db, period, e, DAY, T(9), T(11))
    _punch(db, period, e, DAY, T(13), T(15))
    _punch(db, period, e, DAY, T(18), T(20))
    stats = att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert (row.punch_in, row.punch_out) == (T(9), T(11))
    assert (row.punch_in2, row.punch_out2) == (T(13), T(20))
    assert any("三段以上" in w for w in stats["warnings"])


def test_single_shift_days_are_untouched(db, period):
    """單段班的算法一個字都不能變。"""
    e = _emp(db, "SS14")
    _shift(db, e, DAY, T(10), T(18, 30))
    _punch(db, period, e, DAY, T(9, 55), T(18, 40))
    att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert (row.punch_in2, row.punch_out2) == (None, None)
    assert (row.shift_in2, row.shift_out2) == (None, None)
    assert (row.effective_in, row.effective_out) == (T(10), T(18, 30))
    assert row.break_minutes == 30          # 在店 8.5 小時 → 一次休息
    assert row.actual_hours == 8.0


# ═══════════════════════════════════════════════════════════════════
#  工具函式
# ═══════════════════════════════════════════════════════════════════

def test_gap_groups_falls_back_to_the_old_behaviour_for_one_segment(db):
    """只有一段時，超過 60 分的空檔照舊當成「不在店」，不會突然多給薪水。"""
    rest, away = att.gap_groups([26, 175, 12], 1)
    assert rest == [[26, 12]] and away == [175]

    rest, away = att.gap_groups([26, 175, 12], 2)
    assert rest == [[26], [12]] and away == [0, 0]

    # 三個空檔、兩段：多出來的大空檔併進最後一段當「不在店」
    rest, away = att.gap_groups([175, 200], 2)
    assert rest == [[], []] and away == [0, 200]


def test_pair_blocks_matches_the_nearest_roster_segment():
    """只打了晚上那一段時，要配到班表的第二段，不能配到早上那段。"""
    pieces = att.pair_blocks([(T(17, 2), None)],
                             [(T(9, 30), T(13, 30)), (T(17), T(22, 30))])
    # 沒打卡的早班那段照樣列出來，而且排在前面（一天照時間順序）
    assert pieces == [(None, None, T(9, 30), T(13, 30)),
                      (T(17, 2), None, T(17), T(22, 30))]


# ═══════════════════════════════════════════════════════════════════
#  升級之前手改過的列
# ═══════════════════════════════════════════════════════════════════

def _manual_single_row(db, period, emp, day):
    """模擬舊版留下來的手改列：只有一段，刷卡是第一次上班～最後一次下班。"""
    row = AttendanceDay(period_id=period.id, employee_id=emp.id, work_date=day,
                        day_type="平日", manual=True, note="主管改過",
                        punch_in=T(10, 36), punch_out=T(22, 25),
                        shift_in=T(10, 30), shift_out=T(13, 30),
                        shift_source="排班表")
    db.add(row); db.flush()
    return row


def test_manual_row_is_not_silently_left_as_one_segment(db, period):
    """手改過的列不會自己長出第二段 —— 不動它，但一定要講出來、標出來。"""
    e = _emp(db, "SS15")
    _shift(db, e, DAY, T(10, 30), T(13, 30), T(17, 30), T(22, 30))
    _punch(db, period, e, DAY, T(10, 36), T(13, 32))
    _punch(db, period, e, DAY, T(17, 21), T(22, 25))
    row = _manual_single_row(db, period, e, DAY)

    stats = att.rebuild_attendance(db, period)
    assert (row.shift_in2, row.shift_out2) == (None, None), "主管填的內容不能被覆蓋"
    assert (row.punch_in2, row.punch_out2) == (None, None)
    assert stats["split_pending"] == 1
    assert any("手改過" in w and "兩頭班" in w for w in stats["warnings"])
    assert att.split_pending_days(db, period) == {row.id}


def test_split_pending_also_catches_punch_only_split_shifts(db, period):
    """沒排班、但打卡中間空了超過 60 分鐘的手改列也要標出來。"""
    e = _emp(db, "SS16")
    _punch(db, period, e, DAY, T(9), T(13))
    _punch(db, period, e, DAY, T(17), T(22))
    row = _manual_single_row(db, period, e, DAY)
    assert att.split_pending_days(db, period) == {row.id}


def test_split_pending_ignores_rows_that_already_have_two_segments(db, period):
    e = _emp(db, "SS17")
    _shift(db, e, DAY, T(10, 30), T(13, 30), T(17, 30), T(22, 30))
    _punch(db, period, e, DAY, T(10, 36), T(13, 32))
    _punch(db, period, e, DAY, T(17, 21), T(22, 25))
    att.rebuild_attendance(db, period)
    row = _row(db, period)
    row.manual = True
    db.flush()
    assert att.split_pending_days(db, period) == set()
    stats = att.rebuild_attendance(db, period)
    assert stats["split_pending"] == 0


def test_reset_rebuilds_both_segments(db, period):
    """按「還原」要用打卡和班表把兩段重建回來。"""
    e = _emp(db, "SS18")
    _shift(db, e, DAY, T(10, 30), T(13, 30), T(17, 30), T(22, 30))
    _punch(db, period, e, DAY, T(10, 36), T(13, 32))
    _punch(db, period, e, DAY, T(17, 21), T(22, 25))
    row = _manual_single_row(db, period, e, DAY)
    att.rebuild_attendance(db, period)

    # 還原：清掉手改，讓重新核算重建（和 routers/month.py 的還原一樣）
    row.manual = False
    row.break_manual = False
    row.shift_in = row.shift_out = None
    blocks = att.punch_blocks(db.scalars(select(PunchRecord).where(
        PunchRecord.period_id == period.id,
        PunchRecord.employee_id == e.id,
        PunchRecord.work_date == DAY)).all())
    row.punch_in, row.punch_out = blocks[0]
    row.punch_in2, row.punch_out2 = blocks[1]
    db.flush()
    stats = att.rebuild_attendance(db, period)

    assert (row.shift_in2, row.shift_out2) == (T(17, 30), T(22, 30))
    assert (row.punch_in2, row.punch_out2) == (T(17, 21), T(22, 25))
    assert stats["split_pending"] == 0
    # 10:30-13:30（3 小時）＋ 17:30-22:30（5 小時，22:25 打卡吃到收店寬限）
    assert row.break_minutes == 0
    assert row.actual_hours == 8.0


# ═══════════════════════════════════════════════════════════════════
#  休息卡：一次最多只算 30 分
# ═══════════════════════════════════════════════════════════════════

def test_punched_break_over_thirty_minutes_is_overtime_not_more_break(db, period):
    """崔采翊的案例：休息卡 31 分鐘被扣了 60 分。

    同樣在店 7.5 小時，沒打休息卡的人只扣 30 分 —— 打了卡反而吃虧。
    現在超過 30 分的部分只記超時，不再多扣一段。
    """
    e = _emp(db, "SS19")
    _shift(db, e, DAY, T(9), T(16, 30))
    _punch(db, period, e, DAY, T(9), T(12, 30))
    _punch(db, period, e, DAY, T(13, 1), T(16, 30))     # 休息 31 分
    att.rebuild_attendance(db, period)
    row = _row(db, period)
    assert row.break_minutes == 30
    assert row.break_late_minutes == 1
    assert row.actual_hours == 7.0                      # 450 - 30 = 420 分
