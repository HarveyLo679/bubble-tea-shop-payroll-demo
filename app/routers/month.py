# -*- coding: utf-8 -*-
"""月結作業：期間、打卡匯入、出勤核算、請假、里程、加減項、獎金。"""
from __future__ import annotations

import calendar
import datetime as dt
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import (Adjustment, AttendanceDay, Employee, LeaveRecord,
                      LeaveType, Mileage, PayPeriod, PunchRecord, RateSet,
                      SupervisorScore, WorkShift)
from ..services import attendance as att
from ..services import bonus as bonus_svc
from ..services import leave as leave_svc
from ..services import policy as policy_svc
from ..services import shifts as shift_svc
from ..services import payroll as payroll_svc
from ..services.payroll import ADJUSTMENT_KINDS, eligible_employees
from .core import ctx, flash, tpl

router = APIRouter(prefix="/periods")


def _d(raw):
    raw = (raw or "").strip()
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        return None


def _t(raw):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        h, m = raw.split(":")[:2]
        return dt.time(int(h) % 24, int(m))
    except (ValueError, IndexError):
        return None


def _dec(raw, default=Decimal(0)):
    raw = (raw or "").strip().replace(",", "")
    if not raw:
        return default
    try:
        return Decimal(raw)
    except InvalidOperation:
        return default


def _get(db, pid) -> PayPeriod | None:
    return db.get(PayPeriod, pid)


def _day_of(db, pid: int, day_id: int) -> AttendanceDay | None:
    """取出這一天，而且要**確定它屬於網址上的這個期間**。

    只用 id 撈的話，鎖定形同虛設：從一個沒鎖定的月份的網址，把 day_id
    換成鎖定月份的某一天，就改得動那一天的班表和刷卡 —— 網址上的 pid
    有檢查鎖定，但改到的根本不是那個月的資料。
    """
    day = db.get(AttendanceDay, day_id)
    return day if day is not None and day.period_id == pid else None


# ═══════════════════════════════════════════════════════════════════
#  期間
# ═══════════════════════════════════════════════════════════════════

@router.get("")
def index(request: Request, db: Session = Depends(get_session)):
    rows = db.scalars(select(PayPeriod)
                      .order_by(PayPeriod.year.desc(), PayPeriod.month.desc())).all()
    stats = {}
    for p in rows:
        stats[p.id] = {
            "punches": db.scalar(select(func.count()).select_from(PunchRecord)
                                 .where(PunchRecord.period_id == p.id)),
            "days": db.scalar(select(func.count()).select_from(AttendanceDay)
                              .where(AttendanceDay.period_id == p.id)),
        }
    rates = db.scalars(select(RateSet).order_by(RateSet.year.desc())).all()
    today = dt.date.today()
    return tpl(request).TemplateResponse("periods.html", ctx(
        request, db, rows=rows, stats=stats, rates=rates,
        default_year=today.year, default_month=today.month))


@router.post("/new")
async def create(request: Request, db: Session = Depends(get_session)):
    form = await request.form()
    try:
        year, month = int(form.get("year")), int(form.get("month"))
    except (TypeError, ValueError):
        flash(request, "請選擇年月", "err")
        return RedirectResponse("/periods", 303)
    if not 1 <= month <= 12:
        flash(request, "月份必須介於 1~12", "err")
        return RedirectResponse("/periods", 303)

    if db.scalars(select(PayPeriod).where(PayPeriod.year == year,
                                          PayPeriod.month == month)).first():
        flash(request, f"{year}年{month:02d}月 已存在", "err")
        return RedirectResponse("/periods", 303)

    roc = year - 1911
    rs = db.scalars(select(RateSet).where(RateSet.year == roc)).first() \
        or db.scalars(select(RateSet).order_by(RateSet.year.desc()).limit(1)).first()
    if rs is None:
        flash(request, "請先建立年度級距與費率", "err")
        return RedirectResponse("/settings/rates", 303)
    if rs.year != roc:
        flash(request, f"尚無民國 {roc} 年費率，暫用 {rs.year} 年，"
                       f"請盡快到「級距與費率」新增年度", "warn")

    p = PayPeriod(year=year, month=month, rate_set_id=rs.id)
    db.add(p)
    db.flush()
    flash(request, f"已建立 {p.label}")
    return RedirectResponse(f"/periods/{p.id}", 303)


@router.get("/{pid}")
def detail(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)

    counts = {
        "punches": db.scalar(select(func.count()).select_from(PunchRecord)
                             .where(PunchRecord.period_id == pid)),
        "unmatched": db.scalar(select(func.count()).select_from(PunchRecord)
                               .where(PunchRecord.period_id == pid,
                                      PunchRecord.employee_id.is_(None))),
        "problems": db.scalar(select(func.count()).select_from(PunchRecord)
                              .where(PunchRecord.period_id == pid,
                                     PunchRecord.problem.is_not(None))),
        "days": db.scalar(select(func.count()).select_from(AttendanceDay)
                          .where(AttendanceDay.period_id == pid)),
        "leaves": db.scalar(select(func.count()).select_from(LeaveRecord)
                            .where(LeaveRecord.period_id == pid)),
    }
    from ..models import PayrollLine
    counts["payroll"] = db.scalar(select(func.count()).select_from(PayrollLine)
                                  .where(PayrollLine.period_id == pid))
    rates = db.get(RateSet, p.rate_set_id) if p.rate_set_id else None
    return tpl(request).TemplateResponse("period_detail.html", ctx(
        request, db, p=p, counts=counts, rates=rates,
        employee_count=len(eligible_employees(db, p))))


@router.post("/{pid}/save")
async def save(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    if p.locked:
        flash(request, "期間已鎖定，無法修改營業額與獎金參數", "err")
        return RedirectResponse(f"/periods/{pid}", 303)
    form = await request.form()
    p.revenue = _dec(form.get("revenue"))
    try:
        p.bad_reviews = max(0, int(form.get("bad_reviews") or 0))
    except ValueError:
        p.bad_reviews = 0
    try:
        p.target_divisor = max(1, int(form.get("target_divisor") or 1))
    except ValueError:
        p.target_divisor = 1
    p.note = (form.get("note") or "").strip() or None
    db.flush()
    flash(request, "已儲存營業額與獎金參數")
    return RedirectResponse(f"/periods/{pid}", 303)


@router.post("/{pid}/lock")
def lock(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p:
        p.locked = not p.locked
        db.flush()
        flash(request, f"{p.label} 已{'鎖定' if p.locked else '解除鎖定'}")
    return RedirectResponse(f"/periods/{pid}", 303)


@router.post("/{pid}/delete")
def remove(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    if p.locked:
        flash(request, "期間已鎖定，無法刪除", "err")
        return RedirectResponse(f"/periods/{pid}", 303)
    label = p.label
    db.delete(p)
    db.flush()
    flash(request, f"已刪除 {label} 及其所有月結資料")
    return RedirectResponse("/periods", 303)


# ═══════════════════════════════════════════════════════════════════
#  打卡匯入
# ═══════════════════════════════════════════════════════════════════

@router.get("/{pid}/punches")
def punches(pid: int, request: Request, only: str = "",
            db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    stmt = select(PunchRecord).where(PunchRecord.period_id == pid)
    if only == "problem":
        stmt = stmt.where(PunchRecord.problem.is_not(None))
    rows = db.scalars(stmt.order_by(PunchRecord.work_date,
                                    PunchRecord.employee_code)).all()
    return tpl(request).TemplateResponse("punches.html", ctx(
        request, db, p=p, rows=rows, only=only))


@router.post("/{pid}/punches/import")
async def punches_import(pid: int, request: Request,
                         file: UploadFile = File(...),
                         db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    if p.locked:
        flash(request, "期間已鎖定，無法匯入", "err")
        return RedirectResponse(f"/periods/{pid}", 303)

    content = await file.read()
    if not content:
        flash(request, "檔案是空的", "err")
        return RedirectResponse(f"/periods/{pid}", 303)

    try:
        res = att.import_punches(db, p, content)
    except ValueError as e:
        flash(request, str(e), "err")
        return RedirectResponse(f"/periods/{pid}", 303)

    stats = att.rebuild_attendance(
        db, p, round_minutes=policy_svc.get_int(db, "shift_round_minutes", 15),
        no_break_hour=policy_svc.get_int(db, "no_break_start_hour", 15))
    msg = (f"匯入 {res.imported} 筆打卡（共讀取 {res.total} 筆，"
           f"跳過 {res.skipped} 筆非本月或無法解析），"
           f"核算出 {stats['days']} 個出勤日、{stats['employees']} 人")
    if stats["removed"]:
        msg += f"，並清掉 {stats['removed']} 個已無打卡紀錄的舊出勤日"
    extra = []
    if stats["forgot"]:
        extra.append(f"忘打卡 {stats['forgot']} 天（已用班表補下班時間）")
    if stats["absent"]:
        extra.append(f"排班未出勤 {stats['absent']} 天")
    if stats["consecutive"]:
        extra.append(f"有 {stats['consecutive']} 天是連續出勤第 8 天以上（僅提醒，不影響薪資）")
    if extra:
        msg += "；" + "、".join(extra)
    flash(request, msg)
    if res.unknown_codes:
        flash(request, "查無對應員工，這些打卡不會計入薪資：" +
              "、".join(sorted(res.unknown_codes)), "warn")
    for w in stats["warnings"][:8]:
        flash(request, w, "warn")
    return RedirectResponse(f"/periods/{pid}/attendance", 303)


# ═══════════════════════════════════════════════════════════════════
#  出勤核算
# ═══════════════════════════════════════════════════════════════════

@router.get("/{pid}/attendance")
def attendance(pid: int, request: Request, emp: int | None = None,
               db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)

    stmt = (select(AttendanceDay, Employee)
            .join(Employee, Employee.id == AttendanceDay.employee_id)
            .where(AttendanceDay.period_id == pid))
    if emp:
        stmt = stmt.where(AttendanceDay.employee_id == emp)
    rows = db.execute(stmt.order_by(Employee.code,
                                    AttendanceDay.work_date)).all()

    summary = {}
    for day, e in rows:
        s = summary.setdefault(e.id, {"emp": e, "normal": 0.0, "ot": 0.0,
                                      "pay": Decimal(0), "days": 0,
                                      "late": 0, "late_days": 0})
        s["normal"] += day.normal_hours or 0
        s["ot"] += day.ot_hours or 0
        s["pay"] += Decimal(day.ot_pay or 0)
        if (day.actual_hours or 0) > 0:
            s["days"] += 1
        if (day.late_minutes or 0) > 0:
            s["late"] += day.late_minutes
            s["late_days"] += 1

    people = eligible_employees(db, p)
    # 手改過、但班表／打卡其實是兩頭班的日子 —— 標一下讓主管知道要處理
    pending = att.split_pending_days(db, p)
    # 畫面上的數字是核算當下的快照。規則改過之後不會自己變，要講出來。
    checks = att.check_days(
        db, p, round_minutes=policy_svc.get_int(db, "shift_round_minutes", 15),
        no_break_hour=policy_svc.get_int(db, "no_break_start_hour", 15))
    return tpl(request).TemplateResponse("attendance.html", ctx(
        request, db, p=p, rows=rows, summary=summary.values(), people=people,
        split_pending=pending, checks=checks,
        stale_count=sum(1 for c in checks.values() if c.stale),
        break_count=sum(1 for c in checks.values() if c.break_differs),
        selected=emp, day_types=["平日", "休息日", "例假日", "國定假日",
                                 "颱風假", "店休"]))


@router.post("/{pid}/attendance/rebuild")
def attendance_rebuild(pid: int, request: Request,
                       db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    if p.locked:
        flash(request, "期間已鎖定", "err")
        return RedirectResponse(f"/periods/{pid}/attendance", 303)
    stats = att.rebuild_attendance(
        db, p, round_minutes=policy_svc.get_int(db, "shift_round_minutes", 15),
        no_break_hour=policy_svc.get_int(db, "no_break_start_hour", 15))
    parts = [f"重新核算 {stats['days']} 個出勤日（手動改過的日期會保留主管填的內容，時數照樣重算）"]
    if stats["removed"]:
        parts.append(f"清掉 {stats['removed']} 個已無打卡紀錄的舊出勤日")
    if stats["forgot"]:
        parts.append(f"忘打卡 {stats['forgot']} 天（已用班表補下班時間）")
    if stats["absent"]:
        parts.append(f"排班未出勤 {stats['absent']} 天")
    if stats["split"]:
        parts.append(f"兩頭班 {stats['split']} 天（兩段各自算時數與休息）")
    if stats["split_pending"]:
        parts.append(f"另有 {stats['split_pending']} 天班表是兩頭班、"
                     f"但那幾列你手改過，系統沒有動它（見下方提醒）")
    if stats["consecutive"]:
        parts.append(f"有 {stats['consecutive']} 天是連續出勤第 8 天以上（僅提醒，不影響薪資）")
    flash(request, "；".join(parts))
    for w in stats["warnings"][:8]:
        flash(request, w, "warn")
    return RedirectResponse(f"/periods/{pid}/attendance", 303)


@router.post("/{pid}/attendance/{day_id}")
async def attendance_edit(pid: int, day_id: int, request: Request,
                          db: Session = Depends(get_session)):
    p = _get(db, pid)
    day = _day_of(db, pid, day_id)
    if day is None or p is None or p.locked:
        flash(request, "無法修改", "err")
        return RedirectResponse(f"/periods/{pid}/attendance", 303)

    form = await request.form()
    # 「手改」只有在**重新核算會覆蓋的欄位**真的被改動時才標記。
    # 以前是按一次「存」就整列凍結 —— 只想補一句備註，結果刷卡和班表
    # 被永久鎖住，之後班表改成兩頭班也進不來。備註、加給分鐘本來就不會
    # 被重新核算覆蓋，不需要靠「手改」保護。
    before = (day.day_type, day.punch_in, day.punch_out,
              day.punch_in2, day.punch_out2, day.shift_in, day.shift_out,
              day.shift_in2, day.shift_out2)
    day.day_type = form.get("day_type") or day.day_type
    day.shift_in = _t(form.get("shift_in"))
    day.shift_out = _t(form.get("shift_out"))
    # 刷卡時間也可以改 —— POS 有時候會漏刷或刷錯，以主管改的為準
    if "punch_in" in form:
        day.punch_in = _t(form.get("punch_in"))
    if "punch_out" in form:
        day.punch_out = _t(form.get("punch_out"))
    # 兩頭班的第二段（早上一段、晚上一段）。四格都清空就退回單段班。
    day.shift_in2 = _t(form.get("shift_in2"))
    day.shift_out2 = _t(form.get("shift_out2"))
    if "punch_in2" in form:
        day.punch_in2 = _t(form.get("punch_in2"))
    if "punch_out2" in form:
        day.punch_out2 = _t(form.get("punch_out2"))
    # 休息分鐘：主管沒動那一格就讓系統依新的在店時間重算
    #（改完下班時間卻還套用舊的休息分鐘，時數就會不對）
    raw_break = (form.get("break_minutes") or "").strip()
    if raw_break.lstrip("-").isdigit():
        submitted = abs(int(raw_break))
        if submitted != (day.break_minutes or 0):
            day.break_minutes = submitted
            day.break_manual = True
    # 加給分鐘只收 0 以上：要扣時間請走遲到那條規則，
    # 不要多開一個沒有紀錄的扣薪管道
    raw_extra = (form.get("extra_minutes") or "").strip()
    day.extra_minutes = abs(int(raw_extra)) if raw_extra.lstrip("-").isdigit() else 0
    day.note = (form.get("note") or "").strip() or None
    after = (day.day_type, day.punch_in, day.punch_out,
             day.punch_in2, day.punch_out2, day.shift_in, day.shift_out,
             day.shift_in2, day.shift_out2)
    if before != after:
        day.manual = True

    emp = db.get(Employee, day.employee_id)
    att.recalc_day(day, emp,
                   policy_svc.get_int(db, "shift_round_minutes", 15),
                   att.gaps_for(db, day),
                   policy_svc.get_int(db, "no_break_start_hour", 15))
    db.flush()
    flash(request, f"已更新 {emp.name} {day.work_date} 的出勤")
    return RedirectResponse(f"/periods/{pid}/attendance?emp={day.employee_id}", 303)


@router.post("/{pid}/attendance/{day_id}/break-auto")
def attendance_break_auto(pid: int, day_id: int, request: Request,
                          db: Session = Depends(get_session)):
    """把「休息分鐘」交回系統自動計算。

    休息那一格只要手動改過一次就永遠不再重算，規則怎麼修都到不了那一列。
    這個按鈕把它放掉，其餘（班表、刷卡、備註、加給）原封不動。
    """
    p = _get(db, pid)
    day = _day_of(db, pid, day_id)
    if day is None or p is None or p.locked:
        flash(request, "無法修改", "err")
        return RedirectResponse(f"/periods/{pid}/attendance", 303)
    was = day.break_minutes
    day.break_manual = False
    emp = db.get(Employee, day.employee_id)
    att.recalc_day(day, emp,
                   policy_svc.get_int(db, "shift_round_minutes", 15),
                   att.gaps_for(db, day),
                   policy_svc.get_int(db, "no_break_start_hour", 15))
    db.flush()
    flash(request, f"{emp.name} {day.work_date} 的休息改回自動計算："
                   f"{was} 分 → {day.break_minutes} 分")
    return RedirectResponse(f"/periods/{pid}/attendance?emp={day.employee_id}", 303)


@router.post("/{pid}/attendance/{day_id}/reset")
def attendance_reset(pid: int, day_id: int, request: Request,
                     db: Session = Depends(get_session)):
    p = _get(db, pid)
    day = _day_of(db, pid, day_id)
    if p is None or p.locked:
        flash(request, "期間已鎖定", "err")
        return RedirectResponse(f"/periods/{pid}/attendance", 303)
    if day:
        day.manual = False
        day.break_manual = False
        day.extra_minutes = 0
        # 刷卡退回 POS 原始值、班表退回排班表（兩頭班連第二段一起還原）。
        # 以前只把班表清成 None，還原完那一列會變成「推定」，排班表上的
        # 第二段要再按一次「重新核算」才會回來 —— 等於沒還原完。
        first = db.scalars(select(PunchRecord).where(
            PunchRecord.period_id == day.period_id,
            PunchRecord.employee_id == day.employee_id,
            PunchRecord.work_date == day.work_date)
            .order_by(PunchRecord.punch_in)).all()
        shift = att.load_shifts(db, day.work_date.year,
                                day.work_date.month).get(
            (day.employee_id, day.work_date))
        shift_segs = []
        if shift:
            shift_segs.append((shift.start_time, shift.end_time))
            if shift.start_time2 and shift.end_time2:
                shift_segs.append((shift.start_time2, shift.end_time2))
        pieces = att.pair_blocks(att.punch_blocks(first), shift_segs)
        day.punch_in, day.punch_out = pieces[0][0], pieces[0][1]
        day.shift_in, day.shift_out = pieces[0][2], pieces[0][3]
        day.punch_in2, day.punch_out2 = \
            (pieces[1][0], pieces[1][1]) if len(pieces) > 1 else (None, None)
        day.shift_in2, day.shift_out2 = \
            (pieces[1][2], pieces[1][3]) if len(pieces) > 1 else (None, None)
        day.shift_source = "排班表" if shift else None
        emp = db.get(Employee, day.employee_id)
        att.recalc_day(day, emp,
                       policy_svc.get_int(db, "shift_round_minutes", 15),
                       att.gaps_for(db, day),
                       policy_svc.get_int(db, "no_break_start_hour", 15))
        db.flush()
        flash(request, "已還原為打卡原始資料")
    return RedirectResponse(f"/periods/{pid}/attendance", 303)


# ═══════════════════════════════════════════════════════════════════
#  請假
# ═══════════════════════════════════════════════════════════════════

@router.get("/{pid}/shifts")
def shifts(pid: int, request: Request, db: Session = Depends(get_session)):
    """排班表：員工 × 日期的網格，選班別再點格子就排好。"""
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)

    shift_svc.ensure_defaults(db)
    people = eligible_employees(db, p)
    days = shift_svc.days_of(p)
    grid = shift_svc.load_grid(db, p)
    tpls = shift_svc.templates(db)
    by_time = {(t.start_time, t.end_time): t for t in tpls}
    by_name_label = {(t.start_time, t.end_time): t.name for t in tpls}

    # 每一格先算好要顯示什麼，模板就不用做判斷
    cells: dict[int, dict] = {}
    totals: dict[int, float] = {}
    for e in people:
        row, hours = {}, 0.0
        for d in days:
            s = grid.get((e.id, d))
            if s is None:
                row[d.day] = None
                continue
            split = bool(s.start_time2 and s.end_time2)
            t = None if split else by_time.get((s.start_time, s.end_time))
            hours += shift_svc.shift_hours(s)
            text = shift_svc.cell_text(s, by_name_label)
            row[d.day] = {"name": t.name if t else ("兩頭班" if split else "自訂"),
                          "value": text,
                          "label": text.replace("-", "–"),
                          "src": s.source or "人工",
                          "idx": tpls.index(t) if t else -1}
        cells[e.id] = row
        totals[e.id] = round(hours, 1)

    # 哪些格子是在畫面上點出來的、哪些是從 Excel 匯進來的。
    # 排班被誤觸時，這是唯一查得出來的線索。
    by_source: dict[str, int] = {}
    for sh in grid.values():
        by_source[sh.source or "人工"] = by_source.get(sh.source or "人工", 0) + 1

    return tpl(request).TemplateResponse("shifts.html", ctx(
        request, db, p=p, people=people, days=days, cells=cells, totals=totals,
        templates=tpls, holidays=att.load_holidays(db, p.year, p.month),
        by_source=by_source,
        round_minutes=policy_svc.get_int(db, "shift_round_minutes", 15)))


@router.post("/{pid}/shifts/save")
async def shifts_save(pid: int, request: Request,
                      db: Session = Depends(get_session)):
    """整張網格一次存檔。"""
    p = _get(db, pid)
    if p is None or p.locked:
        flash(request, "期間已鎖定或不存在", "err")
        return RedirectResponse(f"/periods/{pid}/shifts", 303)

    form = await request.form()
    tpl_by_name = {t.name: t for t in shift_svc.templates(db)}
    people = {e.id for e in eligible_employees(db, p)}
    cells = {}
    for key, raw in form.multi_items():
        if not key.startswith("c_"):
            continue
        try:
            _, emp_raw, day_raw = key.split("_", 2)
            emp_id, day_no = int(emp_raw), int(day_raw)
            day = dt.date(p.year, p.month, day_no)
        except (ValueError, IndexError):
            continue
        if emp_id not in people:
            continue
        cells[(emp_id, day)] = shift_svc.parse_cell(raw, tpl_by_name)

    res = shift_svc.save_grid(db, p, cells)
    if res.changed:
        att.rebuild_attendance(
            db, p, round_minutes=policy_svc.get_int(db, "shift_round_minutes", 15),
            no_break_hour=policy_svc.get_int(db, "no_break_start_hour", 15))
        flash(request, f"排班已儲存（新增 {res.added}、修改 {res.updated}、"
                       f"清除 {res.removed}），出勤已同步重新核算")
    else:
        flash(request, "沒有任何變更")
    return RedirectResponse(f"/periods/{pid}/shifts", 303)


@router.post("/{pid}/shifts/import")
async def shifts_import(pid: int, request: Request,
                        file: UploadFile = File(...),
                        db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None or p.locked:
        flash(request, "期間已鎖定或不存在", "err")
        return RedirectResponse(f"/periods/{pid}/shifts", 303)

    content = await file.read()
    if not content:
        flash(request, "檔案是空的", "err")
        return RedirectResponse(f"/periods/{pid}/shifts", 303)
    try:
        res = shift_svc.import_shifts(db, p, content, file.filename or "")
    except ValueError as e:
        flash(request, str(e), "err")
        return RedirectResponse(f"/periods/{pid}/shifts", 303)

    s = res.save
    flash(request, f"匯入 {res.matched_employees} 位員工、{res.cells} 格排班"
                   f"（新增 {s.added}、修改 {s.updated}、清除 {s.removed}）"
                   + (f"，其中 {res.split_cells} 格是兩頭班"
                      if res.split_cells else ""))
    # 日期涵蓋範圍要講出來。整個月少掉一大段（Excel 年份寫錯就會這樣）
    # 光看「匯入幾格」是看不出來的，要有天數才對得出哪裡不對。
    if res.days:
        lo, hi = min(res.days), max(res.days)
        last = calendar.monthrange(p.year, p.month)[1]
        msg = (f"日期涵蓋 {lo.month}/{lo.day} ～ {hi.month}/{hi.day}，"
               f"共 {len(res.days)} 天")
        if len(res.days) < last:
            missing = sorted(set(range(1, last + 1))
                             - {d.day for d in res.days})
            flash(request, msg + f"。這個月有 {last} 天，"
                  f"以下日期沒有出現在檔案裡："
                  + "、".join(str(d) for d in missing[:15])
                  + ("…" if len(missing) > 15 else ""), "warn")
        else:
            flash(request, msg)
    for w in s.problems[:5]:
        flash(request, w, "warn")
    if res.unknown:
        flash(request, "查無對應員工，這些列已略過："
              + "、".join(sorted(x for x in res.unknown if x)[:10])
              + "。班表上寫的如果是暱稱（阿明哥、Alex、小芳…），"
                "請到「員工 → 編輯」把「班表暱稱」填上再匯一次", "warn")
    for w in res.problems[:5]:
        flash(request, w, "warn")
    if s.changed:
        att.rebuild_attendance(
            db, p, round_minutes=policy_svc.get_int(db, "shift_round_minutes", 15),
            no_break_hour=policy_svc.get_int(db, "no_break_start_hour", 15))
    return RedirectResponse(f"/periods/{pid}/shifts", 303)


@router.get("/{pid}/shifts/export")
def shifts_export(pid: int, request: Request,
                  db: Session = Depends(get_session)):
    from urllib.parse import quote
    from fastapi.responses import Response
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    shift_svc.ensure_defaults(db)
    data = shift_svc.export_book(db, p, eligible_employees(db, p))
    filename = f"排班表_{p.label}.xlsx"
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f"attachment; filename*=UTF-8''{quote(filename)}"})


@router.post("/{pid}/shifts/templates")
async def shift_templates_save(pid: int, request: Request,
                               db: Session = Depends(get_session)):
    """新增／修改／刪除班別範本。"""
    from ..models import ShiftTemplate
    form = await request.form()

    if form.get("delete"):
        row = db.get(ShiftTemplate, int(form["delete"])) \
            if str(form["delete"]).isdigit() else None
        if row:
            db.delete(row)
            db.flush()
            flash(request, f"已刪除班別「{row.name}」（已排好的班不受影響）")
        return RedirectResponse(f"/periods/{pid}/shifts", 303)

    for row in db.scalars(select(ShiftTemplate)).all():
        start, end = _t(form.get(f"t{row.id}_start")), _t(form.get(f"t{row.id}_end"))
        name = (form.get(f"t{row.id}_name") or "").strip()
        if name:
            row.name = name
        if start and end:
            row.start_time, row.end_time = start, end

    name = (form.get("new_name") or "").strip()
    start, end = _t(form.get("new_start")), _t(form.get("new_end"))
    if name and start and end:
        exists = db.scalars(select(ShiftTemplate)
                            .where(ShiftTemplate.name == name)).first()
        if exists:
            flash(request, f"班別「{name}」已存在", "err")
        else:
            db.add(ShiftTemplate(name=name, start_time=start, end_time=end,
                                 sort=99))
    elif name or start or end:
        flash(request, "新增班別要同時填名稱、上班與下班時間", "err")

    db.flush()
    flash(request, "班別已更新")
    return RedirectResponse(f"/periods/{pid}/shifts", 303)


@router.get("/{pid}/leaves")
def leaves(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    rows = db.execute(
        select(LeaveRecord, Employee, LeaveType)
        .join(Employee, Employee.id == LeaveRecord.employee_id)
        .join(LeaveType, LeaveType.id == LeaveRecord.leave_type_id)
        .where(LeaveRecord.period_id == pid)
        .order_by(LeaveRecord.leave_date, Employee.code)).all()
    types = db.scalars(select(LeaveType).where(LeaveType.active.is_(True))
                       .order_by(LeaveType.id)).all()
    return tpl(request).TemplateResponse("leaves.html", ctx(
        request, db, p=p, rows=rows, types=types,
        people=eligible_employees(db, p)))


@router.post("/{pid}/leaves/add")
async def leave_add(pid: int, request: Request,
                    db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None or p.locked:
        flash(request, "期間已鎖定或不存在", "err")
        return RedirectResponse(f"/periods/{pid}/leaves", 303)

    form = await request.form()
    emp = db.get(Employee, int(form.get("employee_id") or 0))
    lt = db.get(LeaveType, int(form.get("leave_type_id") or 0))
    date = _d(form.get("leave_date"))
    if not (emp and lt and date):
        flash(request, "請選擇員工、假別與日期", "err")
        return RedirectResponse(f"/periods/{pid}/leaves", 303)
    if date.year != p.year or date.month != p.month:
        flash(request, f"請假日期必須落在 {p.label}", "err")
        return RedirectResponse(f"/periods/{pid}/leaves", 303)

    full_day = form.get("full_day") == "1"
    start, end = _t(form.get("start_time")), _t(form.get("end_time"))
    brk = int((form.get("break_minutes") or "0").strip() or 0)
    minutes = leave_svc.minutes_of(start, end, brk, full_day,
                                   emp.hours_per_day or 8)
    if minutes <= 0:
        flash(request, "請假時數為 0，請確認起訖時間", "err")
        return RedirectResponse(f"/periods/{pid}/leaves", 303)

    rec = LeaveRecord(period_id=pid, employee_id=emp.id, leave_type_id=lt.id,
                      leave_date=date, start_time=start, end_time=end,
                      break_minutes=brk, minutes=minutes, full_day=full_day,
                      keeps_attendance_bonus=(form.get("keeps") == "1"
                                              if form.get("keeps") is not None
                                              else lt.keeps_attendance_bonus),
                      pay_ratio=lt.pay_ratio,
                      note=(form.get("note") or "").strip() or None)
    rec.deduction = leave_svc.calc_deduction(
        rec, emp.effective_hourly_at(p.year, p.month))
    db.add(rec)
    db.flush()
    flash(request, f"已新增 {emp.name} 的{lt.code}"
                   f"（{minutes} 分鐘，扣薪 {rec.deduction:,.0f} 元）")
    return RedirectResponse(f"/periods/{pid}/leaves", 303)


@router.post("/{pid}/leaves/{rec_id}/delete")
def leave_delete(pid: int, rec_id: int, request: Request,
                 db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None or p.locked:
        flash(request, "期間已鎖定或不存在", "err")
        return RedirectResponse(f"/periods/{pid}/leaves", 303)
    rec = db.get(LeaveRecord, rec_id)
    # 只認 id 會讓這個畫面刪得掉別的月份的紀錄（連鎖定的月份也擋不住），
    # 所以要確認這筆真的屬於這個期間。
    if rec is not None and rec.period_id != pid:
        rec = None
    if rec:
        db.delete(rec)
        db.flush()
        flash(request, "已刪除請假紀錄")
    return RedirectResponse(f"/periods/{pid}/leaves", 303)


# ═══════════════════════════════════════════════════════════════════
#  里程 / 加減項
# ═══════════════════════════════════════════════════════════════════

@router.get("/{pid}/extras")
def extras(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    people = eligible_employees(db, p)
    mileage = {m.employee_id: m for m in db.scalars(
        select(Mileage).where(Mileage.period_id == pid)).all()}
    adjustments = db.execute(
        select(Adjustment, Employee)
        .join(Employee, Employee.id == Adjustment.employee_id)
        .where(Adjustment.period_id == pid).order_by(Employee.code)).all()
    return tpl(request).TemplateResponse("extras.html", ctx(
        request, db, p=p, people=people, mileage=mileage,
        mileage_rate=_mileage_rate(db, mileage),
        adjustments=adjustments, kinds=ADJUSTMENT_KINDS))


def _mileage_rate(db, mileage: dict) -> Decimal:
    """這個月里程頁上要預設顯示的單價。

    **已經登過里程的月份一律沿用那個月存下來的單價**，只有還沒有紀錄的
    月份才用政策設定。否則以後把預設從 2 元調成 3 元，隨便打開一個還沒
    鎖定的舊月份按存檔，那個月的金額就被偷偷改掉了。
    """
    for row in mileage.values():
        # 存的是 0 也算「這個月登過了」—— 用 if row.rate 會把 0 當成沒資料，
        # 然後改去吃政策預設，等於把那個月的單價換掉。
        if row.rate is not None:
            return Decimal(row.rate)
    return _policy_rate(db)


def _policy_rate(db) -> Decimal:
    """政策設定的里程單價。_dec 吃的是表單字串，這裡的來源是浮點數。"""
    try:
        v = Decimal(str(policy_svc.get(db, "mileage_per_km", 2)))
    except InvalidOperation:
        return Decimal(2)
    # 設定存的是浮點數，直接丟到畫面上會變成「3.0」
    return v.quantize(Decimal(1)) if v == v.to_integral_value() else v


@router.post("/{pid}/extras/mileage")
async def mileage_save(pid: int, request: Request,
                       db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None or p.locked:
        flash(request, "期間已鎖定", "err")
        return RedirectResponse(f"/periods/{pid}/extras", 303)
    form = await request.form()
    rate = _dec(form.get("rate"), _policy_rate(db))
    # 畫面上的 number 欄位擋不住直接送上來的負數，會算出負的津貼
    # —— 等於在薪水裡扣錢，而且沒有任何地方看得出來是里程扣的。
    if rate < 0:
        flash(request, "里程單價不能是負數，沒有存進去", "err")
        return RedirectResponse(f"/periods/{pid}/extras", 303)
    n = 0
    for emp in eligible_employees(db, p):
        km_raw = (form.get(f"km_{emp.id}") or "").strip()
        km = float(km_raw) if km_raw.replace(".", "", 1).isdigit() else 0.0
        row = db.scalars(select(Mileage).where(Mileage.period_id == pid,
                                               Mileage.employee_id == emp.id)).first()
        if km <= 0:
            if row:
                db.delete(row)
            continue
        if row is None:
            row = Mileage(period_id=pid, employee_id=emp.id)
            db.add(row)
        row.km, row.rate = km, rate
        row.amount = Decimal(str(km)) * rate
        n += 1
    db.flush()
    flash(request, f"已儲存 {n} 筆里程津貼")
    return RedirectResponse(f"/periods/{pid}/extras", 303)


@router.post("/{pid}/extras/adjustment")
async def adjustment_add(pid: int, request: Request,
                         db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None or p.locked:
        flash(request, "期間已鎖定", "err")
        return RedirectResponse(f"/periods/{pid}/extras", 303)
    form = await request.form()
    emp_id = int(form.get("employee_id") or 0)
    kind = form.get("kind")
    amount = _dec(form.get("amount"))
    if not emp_id or not kind or amount == 0:
        flash(request, "請選擇員工、項目並輸入金額", "err")
        return RedirectResponse(f"/periods/{pid}/extras", 303)

    deduction_kinds = {"代扣所得稅", "代扣補充保費", "其他代扣", "已付現金"}
    if kind in deduction_kinds and amount > 0:
        amount = -amount        # 減項一律存負數，避免主管填錯正負
    db.add(Adjustment(period_id=pid, employee_id=emp_id, kind=kind,
                      amount=amount,
                      note=(form.get("note") or "").strip() or None))
    db.flush()
    flash(request, "已新增加減項")
    return RedirectResponse(f"/periods/{pid}/extras", 303)


@router.post("/{pid}/extras/adjustment/{adj_id}/delete")
def adjustment_delete(pid: int, adj_id: int, request: Request,
                      db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None or p.locked:
        flash(request, "期間已鎖定或不存在", "err")
        return RedirectResponse(f"/periods/{pid}/extras", 303)
    a = db.get(Adjustment, adj_id)
    if a is not None and a.period_id != pid:
        a = None                # 同上：不能靠 id 跨月刪
    if a:
        db.delete(a)
        db.flush()
        flash(request, "已刪除")
    return RedirectResponse(f"/periods/{pid}/extras", 303)


# ═══════════════════════════════════════════════════════════════════
#  幹部評分（2026-09 正職新制）
# ═══════════════════════════════════════════════════════════════════

@router.get("/{pid}/scores")
def scores(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    rows = {s.employee_id: s for s in db.scalars(
        select(SupervisorScore).where(SupervisorScore.period_id == pid)).all()}
    people = [e for e in eligible_employees(db, p) if e.is_fulltime]
    return tpl(request).TemplateResponse("scores.html", ctx(
        request, db, p=p, people=people, scores=rows,
        items=SupervisorScore.ITEMS,
        full_score=sum(c for _f, _n, c in SupervisorScore.ITEMS),
        bonus_max=int(bonus_svc.setting(db, "score_bonus_max", 5000)),
        active=(p.year * 100 + p.month) >= payroll_svc.SCORE_BONUS_FROM_YM))


@router.post("/{pid}/scores")
async def scores_save(pid: int, request: Request,
                      db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None or p.locked:
        flash(request, "期間已鎖定或不存在", "err")
        return RedirectResponse(f"/periods/{pid}/scores", 303)

    form = await request.form()
    rows = {s.employee_id: s for s in db.scalars(
        select(SupervisorScore).where(SupervisorScore.period_id == pid)).all()}
    changed = capped = 0
    for emp in eligible_employees(db, p):
        if not emp.is_fulltime:
            continue
        # 整列都空白 = 還沒評分，不要建一筆 0 分的紀錄 ——
        # 「沒評分」和「評 0 分」在薪資試算是兩件事（前者會出警告）。
        raw = {f: (form.get(f"s{emp.id}_{f}") or "").strip()
               for f, _n, _c in SupervisorScore.ITEMS}
        row = rows.get(emp.id)
        if not any(raw.values()):
            if row is not None:
                db.delete(row)
                changed += 1
            continue
        fresh = row is None
        if fresh:
            row = SupervisorScore(period_id=pid, employee_id=emp.id)
            db.add(row)
        touched = fresh
        for f, name, cap in SupervisorScore.ITEMS:
            try:
                v = int(float(raw[f] or 0))
            except ValueError:
                v = 0
            if v > cap:
                capped += 1
                v = cap
            v = max(0, v)
            if getattr(row, f, None) != v:
                touched = True
            setattr(row, f, v)
        note = (form.get(f"s{emp.id}_note") or "").strip() or None
        if row.note != note:
            touched = True
        row.note = note
        changed += bool(touched)     # 分數改了也算變更，不是只有新增／刪除
    db.flush()
    if capped:
        flash(request, f"有 {capped} 個項目超過該項上限，已自動調回上限", "warn")
    flash(request, f"已儲存 {changed} 位人員的評分。要反映到薪資，"
                   f"請到清冊按「重新試算」。" if changed else "沒有變更")
    return RedirectResponse(f"/periods/{pid}/scores", 303)


# ═══════════════════════════════════════════════════════════════════
#  獎金試算
# ═══════════════════════════════════════════════════════════════════

@router.get("/{pid}/bonus")
def bonus(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _get(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    result = bonus_svc.calculate(db, p, eligible_employees(db, p))
    return tpl(request).TemplateResponse("bonus.html", ctx(
        request, db, p=p, result=result))
