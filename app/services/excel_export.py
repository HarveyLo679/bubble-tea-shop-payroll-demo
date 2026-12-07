# -*- coding: utf-8 -*-
"""Excel 匯出 — 給會計師、給銀行、留存備查用。"""
from __future__ import annotations

import datetime as dt
import io
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (AttendanceDay, Company, Employee, PayPeriod,
                      RateSet)
from . import payroll as payroll_svc
from .insurance import calc_health, calc_labor, calc_pension, wage_arrears_total

HEAD_FILL = PatternFill("solid", fgColor="1F3A5F")
HEAD_FONT = Font(color="FFFFFF", bold=True, size=10)
TITLE_FONT = Font(bold=True, size=14)
TOTAL_FILL = PatternFill("solid", fgColor="EEF2F7")
THIN = Side(style="thin", color="C8D0DA")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
MONEY_FMT = "#,##0"


def _save(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _header(ws, row: int, headers: list[str], widths: list[int] | None = None,
            freeze_cols: int = 0):
    for i, h in enumerate(headers, start=1):
        c = ws.cell(row, i, h)
        c.fill, c.font, c.border = HEAD_FILL, HEAD_FONT, BORDER
        c.alignment = Alignment(horizontal="center", vertical="center",
                                wrap_text=True)
    ws.row_dimensions[row].height = 30
    for i, w in enumerate(widths or [], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    # freeze_cols＝往右捲時要釘住的欄數（通常是員工編號＋姓名），
    # 欄位一多，不釘住就會對錯人
    ws.freeze_panes = ws.cell(row + 1, freeze_cols + 1)


def _write(ws, row: int, values: list, money_from: int = 0):
    for i, v in enumerate(values, start=1):
        c = ws.cell(row, i, v)
        c.border = BORDER
        if money_from and i >= money_from and isinstance(v, (int, float, Decimal)):
            c.number_format = MONEY_FMT


def _title(ws, text: str, span: int):
    ws.cell(1, 1, text).font = TITLE_FONT
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max(span, 1))
    ws.row_dimensions[1].height = 24


def _company(db: Session) -> Company | None:
    return db.scalars(select(Company)).first()


def _f(v) -> float:
    return float(v or 0)


# ═══════════════════════════════════════════════════════════════════
#  薪資清冊
# ═══════════════════════════════════════════════════════════════════

PAYROLL_COLUMNS = [
    ("類別", "employment_type"), ("員工編號", None), ("姓名", None),
    ("主管職稱", "title"), ("在職天數", "worked_days"), ("投保天數", "insured_days"),
    ("底薪(正職)", "base_pay"), ("底薪(計時)", "hourly_pay"),
    ("正常班時數", "normal_hours"), ("全勤津貼", "attendance_allowance"),
    ("加班津貼", "overtime_allowance"), ("主管加給", "supervisor_allowance"),
    ("輪班津貼", "shift_allowance"), ("幹部評分獎金", "score_bonus"),
    ("店長獎金", "manager_bonus"), ("達標獎金", "target_bonus"),
    ("零差評獎金", "zero_review_bonus"), ("里程津貼", "mileage"),
    ("其他津貼", "other_allowance"),
    ("請假扣薪(有全勤)", "leave_deduction_keep"),
    ("請假扣薪(無全勤)", "leave_deduction_lose"),
    ("遲到分鐘", "late_minutes"), ("遲到扣薪分鐘", "late_paid_minutes"),
    ("遲到扣薪", "late_deduction"),
    ("免稅加班費(平日)", "ot_tax_free"), ("免稅加班費(國定)", "ot_tax_free_holiday"),
    ("免稅特休未休", "annual_leave_cash"),
    ("實發合計(正職)", "gross_fulltime"), ("實發合計(計時)", "gross_parttime"),
    ("代扣所得稅", "tax_withheld"), ("代扣勞保費", "labor_fee"),
    ("代扣健保費", "health_fee"), ("代扣補充保費", "supplement_fee"),
    ("身障補助保費", "disability_subsidy"),
    ("代扣勞退自提", "pension_self"), ("其他代扣", "other_deduction"),
    ("已付現金", "cash_paid"), ("轉帳金額", "transfer_amount"),
    ("應稅薪資", "taxable_salary"), ("二代健保薪資", "supplement_base"),
    ("預估補充保費", "supplement_estimate"),
    ("勞保費(含就保)", "employer_labor"),
    ("職災保險費", "employer_occupational"), ("健保費", "employer_health"),
    ("勞退提繳", "employer_pension"), ("備註", "note"),
]


def payroll_book(db: Session, p: PayPeriod) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "薪資清冊"
    lines = payroll_svc.lines_for(db, p)

    _title(ws, f"{_company(db).name if _company(db) else ''} {p.label} 薪資清冊",
           len(PAYROLL_COLUMNS))
    ws.cell(2, 1, f"列印時間 {dt.datetime.now():%Y-%m-%d %H:%M}")

    headers = [h for h, _ in PAYROLL_COLUMNS]
    widths = [7, 12, 10, 9] + [10] * (len(headers) - 5) + [30]
    _header(ws, 3, headers, widths, freeze_cols=3)   # 類別、員工編號、姓名

    r = 4
    for line, emp in lines:
        vals = []
        for _h, attr in PAYROLL_COLUMNS:
            if attr is None:
                vals.append(emp.code if _h == "員工編號" else emp.name)
            else:
                v = getattr(line, attr)
                vals.append(_f(v) if isinstance(v, Decimal) else v)
        _write(ws, r, vals, money_from=7)
        r += 1

    totals = payroll_svc.totals(lines)
    trow = ["合計", "", "", "", "", ""]
    for _h, attr in PAYROLL_COLUMNS[6:]:
        trow.append(_f(totals.get(attr)) if attr in totals else "")
    _write(ws, r, trow, money_from=7)
    for i in range(1, len(headers) + 1):
        ws.cell(r, i).fill = TOTAL_FILL
        ws.cell(r, i).font = Font(bold=True)

    rates = db.get(RateSet, p.rate_set_id) if p.rate_set_id else None
    if rates:
        arrears = wage_arrears_total(rates, [l.wage_arrears_base for l, _ in lines])
        ws.cell(r + 2, 1, "積欠工資墊償基金（公司負擔）")
        c = ws.cell(r + 2, 3, _f(arrears))
        c.number_format = MONEY_FMT
    return _save(wb)


# ═══════════════════════════════════════════════════════════════════
#  轉帳表
# ═══════════════════════════════════════════════════════════════════

def transfer_book(db: Session, p: PayPeriod) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "薪資轉帳表"
    company = _company(db)
    lines = [(l, e) for l, e in payroll_svc.lines_for(db, p)
             if Decimal(l.transfer_amount or 0) > 0]

    _title(ws, f"{company.name if company else ''} {p.label} 薪資轉帳表", 5)
    _header(ws, 3, ["序", "員工姓名", "薪資帳號", "轉帳金額", "備註"],
            [6, 14, 26, 14, 30])
    r = 4
    for i, (line, emp) in enumerate(lines, start=1):
        _write(ws, r, [i, emp.name, emp.bank_account or "（未填）",
                       _f(line.transfer_amount),
                       "" if emp.bank_account else "缺薪資帳號"], money_from=4)
        r += 1
    _write(ws, r, ["", "合計", "",
                   _f(sum(Decimal(l.transfer_amount or 0) for l, _ in lines)), ""],
           money_from=4)
    for i in range(1, 6):
        ws.cell(r, i).fill = TOTAL_FILL
        ws.cell(r, i).font = Font(bold=True)
    return _save(wb)


# ═══════════════════════════════════════════════════════════════════
#  勞健保勞退明細
# ═══════════════════════════════════════════════════════════════════

def insurance_book(db: Session, p: PayPeriod) -> bytes:
    wb = Workbook()
    rates = db.get(RateSet, p.rate_set_id) if p.rate_set_id else None
    people = payroll_svc.eligible_employees(db, p)

    # ── 勞保 ──
    ws = wb.active
    ws.title = "勞保"
    _title(ws, f"{p.label} 勞工保險明細表", 17)
    _header(ws, 3, ["序", "類別", "員工編號", "姓名", "加保日期", "退保日期",
                    "約定薪資", "勞保投保薪資", "職保投保薪資",
                    "勞保天數", "職保天數",
                    "勞保費(員工)", "政府補助", "勞保費(公司)", "職保費(公司)",
                    "工資墊償基數", "備註"],
            [5, 7, 12, 10, 12, 12, 11, 12, 12, 9, 9, 12, 10, 12, 12, 12, 24],
            freeze_cols=4)
    r, bases = 4, []
    t_emp = t_er = t_occ = t_sub = Decimal(0)
    for i, e in enumerate(people, start=1):
        res = calc_labor(db, rates, e, p.year, p.month) if rates else None
        if res is None:
            continue
        _write(ws, r, [i, e.employment_type, e.code, e.name, e.insured_on,
                       e.uninsured_on, _f(e.agreed_salary_at(p.year, p.month)),
                       res.insured_salary,
                       res.occupational_salary, res.days, res.occupational_days,
                       _f(res.employee_fee), _f(res.subsidy),
                       _f(res.employer_fee), _f(res.occupational_fee),
                       _f(res.wage_arrears_base), res.note], money_from=7)
        bases.append(res.wage_arrears_base)
        t_emp += res.employee_fee
        t_er += res.employer_fee
        t_occ += res.occupational_fee
        t_sub += res.subsidy
        r += 1
    _write(ws, r, ["", "合計", "", "", "", "", "", "", "", "", "",
                   _f(t_emp), _f(t_sub), _f(t_er), _f(t_occ), "", ""], money_from=7)
    for i in range(1, 18):
        ws.cell(r, i).fill = TOTAL_FILL
    if rates:
        ws.cell(r + 2, 1, "積欠工資墊償基金")
        ws.cell(r + 2, 3, _f(wage_arrears_total(rates, bases))).number_format = MONEY_FMT

    # ── 健保 ──
    ws = wb.create_sheet("健保")
    _title(ws, f"{p.label} 全民健康保險明細表", 10)
    _header(ws, 3, ["序", "員工編號", "姓名", "身分別", "投保金額",
                    "健保費(員工)", "政府補助", "健保費(公司)",
                    "二代健保薪資", "備註"],
            [5, 12, 10, 10, 12, 12, 10, 12, 12, 26], freeze_cols=3)
    r = 4
    t_emp = t_er = t_sub = Decimal(0)
    for i, e in enumerate(people, start=1):
        res = calc_health(db, rates, e, p.year, p.month) if rates else None
        if res is None:
            continue
        note = "當月中途轉出，免收" if res.mid_month_resign else ""
        deps = [x for x in res.rows if x.role == "C.眷屬"]
        if deps:
            note = (note + f"；含 {len(deps)} 位眷屬").lstrip("；")
        _write(ws, r, [i, e.code, e.name, e.health_role, res.insured_salary,
                       _f(res.employee_fee), _f(res.subsidy),
                       _f(res.employer_fee),
                       res.supplement_base, note], money_from=5)
        t_emp += res.employee_fee
        t_er += res.employer_fee
        t_sub += res.subsidy
        r += 1
    _write(ws, r, ["", "合計", "", "", "", _f(t_emp), _f(t_sub), _f(t_er), "", ""],
           money_from=5)
    for i in range(1, 11):
        ws.cell(r, i).fill = TOTAL_FILL

    # ── 勞退 ──
    ws = wb.create_sheet("勞退")
    _title(ws, f"{p.label} 勞工退休金提繳明細表", 9)
    _header(ws, 3, ["序", "員工編號", "姓名", "月提繳工資", "提繳天數",
                    "自提率", "公司提繳(6%)", "員工自提", "備註"],
            [5, 12, 10, 12, 10, 9, 13, 12, 26])
    r = 4
    t_er = t_emp = Decimal(0)
    for i, e in enumerate(people, start=1):
        if rates is None:
            continue
        lab = calc_labor(db, rates, e, p.year, p.month)
        res = calc_pension(db, rates, e, p.year, p.month, lab.days)
        _write(ws, r, [i, e.code, e.name, res.pension_salary, res.days,
                       f"{res.self_rate * 100:g}%", _f(res.employer_fee),
                       _f(res.employee_fee), res.note], money_from=4)
        t_er += res.employer_fee
        t_emp += res.employee_fee
        r += 1
    _write(ws, r, ["", "合計", "", "", "", "", _f(t_er), _f(t_emp), ""], money_from=4)
    for i in range(1, 10):
        ws.cell(r, i).fill = TOTAL_FILL
    return _save(wb)


# ═══════════════════════════════════════════════════════════════════
#  出勤加班核算
# ═══════════════════════════════════════════════════════════════════

def attendance_book(db: Session, p: PayPeriod) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "出勤明細"
    _title(ws, f"{p.label} 出勤．加班核算表", 22)
    # 這排標題必須和底下 _write 的順序一一對應
    # 兩頭班（2 段班）多出「第二段」四欄；單段班那四欄留空
    _header(ws, 3, ["員工編號", "姓名", "類別", "日期", "日別", "刷卡起",
                    "刷卡迄", "班表起", "班表迄",
                    "刷卡起2", "刷卡迄2", "班表起2", "班表迄2",
                    "來源", "遲到(分)", "早退(分)",
                    "休息(分)", "休息超時(分)", "加給(分)", "實際時數",
                    "正常班時數", "加班時數", "加班費", "國定加給(免稅)",
                    "手改", "備註"],
            [12, 10, 7, 12, 9, 9, 9, 9, 9, 9, 9, 9, 9, 8, 9, 9, 9, 11, 9,
             10, 11, 10, 10, 13, 7, 24],
            freeze_cols=2)

    rows = db.execute(
        select(AttendanceDay, Employee)
        .join(Employee, Employee.id == AttendanceDay.employee_id)
        .where(AttendanceDay.period_id == p.id)
        .order_by(Employee.code, AttendanceDay.work_date)).all()

    r = 4
    for day, e in rows:
        _write(ws, r, [e.code, e.name, e.employment_type, day.work_date,
                       day.day_type,
                       day.punch_in.strftime("%H:%M") if day.punch_in else "",
                       day.punch_out.strftime("%H:%M") if day.punch_out else "",
                       day.shift_in.strftime("%H:%M") if day.shift_in else "",
                       day.shift_out.strftime("%H:%M") if day.shift_out else "",
                       day.punch_in2.strftime("%H:%M") if day.punch_in2 else "",
                       day.punch_out2.strftime("%H:%M") if day.punch_out2 else "",
                       day.shift_in2.strftime("%H:%M") if day.shift_in2 else "",
                       day.shift_out2.strftime("%H:%M") if day.shift_out2 else "",
                       day.shift_source or "推定",
                       day.late_minutes or 0, day.early_leave_minutes or 0,
                       day.break_minutes, day.break_late_minutes or 0,
                       day.extra_minutes or 0,
                       day.actual_hours, day.normal_hours,
                       day.ot_hours, _f(day.ot_pay), _f(day.ot_pay_holiday),
                       "V" if day.manual else "", day.note], money_from=23)
        r += 1

    # 每人小計
    ws2 = wb.create_sheet("每人小計")
    _title(ws2, f"{p.label} 每人出勤小計", 7)
    _header(ws2, 3, ["員工編號", "姓名", "類別", "出勤天數", "正常班時數",
                     "加班時數", "加班費合計", "遲到(分)"],
            [12, 10, 7, 10, 12, 11, 12, 10])
    agg: dict[int, dict] = {}
    for day, e in rows:
        a = agg.setdefault(e.id, {"e": e, "days": 0, "normal": 0.0,
                                  "ot": 0.0, "pay": Decimal(0), "late": 0})
        if (day.actual_hours or 0) > 0:
            a["days"] += 1
        a["normal"] += day.normal_hours or 0
        a["ot"] += day.ot_hours or 0
        a["pay"] += Decimal(day.ot_pay or 0)
        a["late"] += day.late_minutes or 0
    r = 4
    for a in agg.values():
        _write(ws2, r, [a["e"].code, a["e"].name, a["e"].employment_type,
                        a["days"], round(a["normal"], 2), round(a["ot"], 2),
                        _f(a["pay"]), a["late"]], money_from=7)
        r += 1
    return _save(wb)


# ═══════════════════════════════════════════════════════════════════
#  給會計師（全年度）
# ═══════════════════════════════════════════════════════════════════

def accountant_book(db: Session, p: PayPeriod) -> bytes:
    """整年度每人每月的薪資／勞退自提／免稅加班費，供申報扣繳憑單。"""
    wb = Workbook()
    ws = wb.active
    ws.title = f"{p.year}年度"
    company = _company(db)
    _title(ws, f"{company.name if company else ''} {p.year - 1911} 年度薪資彙總"
               f"（給會計師）", 42)

    periods = db.scalars(select(PayPeriod).where(PayPeriod.year == p.year)
                         .order_by(PayPeriod.month)).all()
    lines_by_period = {q.id: {l.employee_id: l
                              for l, _ in payroll_svc.lines_for(db, q)}
                       for q in periods}

    emp_ids = sorted({eid for m in lines_by_period.values() for eid in m})
    employees = {e.id: e for e in db.scalars(
        select(Employee).where(Employee.id.in_(emp_ids))).all()} if emp_ids else {}

    headers = ["編號", "姓名", "身分證字號", "地址"]
    for q in periods:
        headers += [f"{q.month}月薪資", f"{q.month}月勞退自提", f"{q.month}月免稅加班費"]
    headers += ["薪資合計", "勞退自提合計", "免稅加班費合計"]
    _header(ws, 3, headers, [7, 10, 14, 34] + [11] * (len(headers) - 4))

    r = 4
    for i, eid in enumerate(emp_ids, start=1):
        e = employees.get(eid)
        vals = [i, e.name if e else "", e.national_id if e else "",
                e.address if e else ""]
        t_sal = t_self = t_free = Decimal(0)
        for q in periods:
            line = lines_by_period[q.id].get(eid)
            if line:
                sal = Decimal(line.taxable_salary or 0)
                slf = -Decimal(line.pension_self or 0)
                free = Decimal(line.ot_tax_free or 0) + Decimal(line.ot_tax_free_holiday or 0)
            else:
                sal = slf = free = Decimal(0)
            vals += [_f(sal), _f(slf), _f(free)]
            t_sal += sal
            t_self += slf
            t_free += free
        vals += [_f(t_sal), _f(t_self), _f(t_free)]
        _write(ws, r, vals, money_from=5)
        r += 1
    return _save(wb)
