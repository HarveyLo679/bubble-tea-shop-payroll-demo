# -*- coding: utf-8 -*-
"""薪資清冊、薪資單、轉帳表，以及勞健保勞退明細與各式報表匯出。"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import (Adjustment, Company, PayPeriod, RateSet,
                      SupplementPayment)
from ..services import excel_export
from ..services import payroll as payroll_svc
from ..services.insurance import (calc_health, calc_labor, calc_pension,
                                  wage_arrears_total)
from .core import ctx, flash, tpl

router = APIRouter(prefix="/periods/{pid}")


def _period(db, pid) -> PayPeriod | None:
    return db.get(PayPeriod, pid)


# ═══════════════════════════════════════════════════════════════════
#  薪資清冊
# ═══════════════════════════════════════════════════════════════════

@router.post("/payroll/run")
def run(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _period(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    try:
        res = payroll_svc.run(db, p)
    except ValueError as e:
        flash(request, str(e), "err")
        return RedirectResponse(f"/periods/{pid}", 303)

    flash(request, f"已試算 {res.lines} 人的薪資；"
                   f"本月工資墊償基金 {res.wage_arrears:,.0f} 元")
    for w in res.warnings[:8]:
        flash(request, w, "warn")
    return RedirectResponse(f"/periods/{pid}/payroll", 303)


@router.get("/payroll")
def payroll(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _period(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    lines = payroll_svc.lines_for(db, p)
    totals = payroll_svc.totals(lines)
    rates = db.get(RateSet, p.rate_set_id) if p.rate_set_id else None
    arrears = wage_arrears_total(rates, [l.wage_arrears_base for l, _ in lines]) \
        if rates else Decimal(0)
    stale = payroll_svc.stale_check(db, p)
    stale_names = [e.name for l, e in lines if l.id in stale]
    return tpl(request).TemplateResponse("payroll.html", ctx(
        request, db, p=p, lines=lines, totals=totals, arrears=arrears,
        stale=stale, stale_names=stale_names))


@router.get("/payslips")
def payslips(pid: int, request: Request, emp: int | None = None,
             db: Session = Depends(get_session)):
    p = _period(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    lines = payroll_svc.lines_for(db, p)
    if emp:
        lines = [(l, e) for l, e in lines if e.id == emp]
    company = db.scalars(select(Company)).first()
    return tpl(request).TemplateResponse("payslips.html", ctx(
        request, db, p=p, lines=lines, company=company, single=bool(emp)))


@router.get("/transfers")
def transfers(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _period(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    lines = [(l, e) for l, e in payroll_svc.lines_for(db, p)
             if Decimal(l.transfer_amount or 0) > 0]
    total = sum(Decimal(l.transfer_amount or 0) for l, _ in lines)
    missing = [e.name for _l, e in lines if not e.bank_account]
    return tpl(request).TemplateResponse("transfers.html", ctx(
        request, db, p=p, lines=lines, total=total, missing=missing))


# ═══════════════════════════════════════════════════════════════════
#  保險明細
# ═══════════════════════════════════════════════════════════════════

@router.get("/insurance")
def insurance(pid: int, request: Request, kind: str = "labor",
              db: Session = Depends(get_session)):
    p = _period(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    rates = db.get(RateSet, p.rate_set_id) if p.rate_set_id else None
    if rates is None:
        flash(request, "此期間尚未指定年度費率", "err")
        return RedirectResponse(f"/periods/{pid}", 303)

    people = payroll_svc.eligible_employees(db, p)
    rows, totals = [], {}

    if kind == "labor":
        bases = []
        for e in people:
            r = calc_labor(db, rates, e, p.year, p.month)
            rows.append({"e": e, "r": r})
            bases.append(r.wage_arrears_base)
        totals = {
            "employee": sum(r["r"].employee_fee for r in rows),
            "employer": sum(r["r"].employer_fee for r in rows),
            "occupational": sum(r["r"].occupational_fee for r in rows),
            "subsidy": sum(r["r"].subsidy for r in rows),
            "arrears": wage_arrears_total(rates, bases),
        }
    elif kind == "health":
        for e in people:
            r = calc_health(db, rates, e, p.year, p.month)
            rows.append({"e": e, "r": r})
        totals = {"employee": sum(r["r"].employee_fee for r in rows),
                  "employer": sum(r["r"].employer_fee for r in rows),
                  "subsidy": sum(r["r"].subsidy for r in rows)}
    else:
        for e in people:
            lab = calc_labor(db, rates, e, p.year, p.month)
            r = calc_pension(db, rates, e, p.year, p.month, lab.days)
            rows.append({"e": e, "r": r})
        totals = {"employer": sum(r["r"].employer_fee for r in rows),
                  "employee": sum(r["r"].employee_fee for r in rows)}

    return tpl(request).TemplateResponse("insurance.html", ctx(
        request, db, p=p, kind=kind, rows=rows, totals=totals, rates=rates))


# ═══════════════════════════════════════════════════════════════════
#  補充保費
# ═══════════════════════════════════════════════════════════════════

@router.get("/supplement")
def supplement(pid: int, request: Request, db: Session = Depends(get_session)):
    p = _period(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    lines = payroll_svc.lines_for(db, p)
    rec = db.scalars(select(SupplementPayment)
                     .where(SupplementPayment.period_id == pid)).first()
    if rec is None:
        rec = SupplementPayment(period_id=pid)
        # 給付日次月 5 日，繳款期限再次月月底
        pay_month = p.month % 12 + 1
        pay_year = p.year + (p.month == 12)
        rec.pay_date = dt.date(pay_year, pay_month, 5)
        due_month = pay_month % 12 + 1
        due_year = pay_year + (pay_month == 12)
        rec.due_date = (dt.date(due_year, due_month, 1) - dt.timedelta(days=1))
        db.add(rec)
        db.flush()
    rec.payable = sum(Decimal(l.supplement_estimate or 0) for l, _ in lines)
    db.flush()
    # 主管實際要扣多少，以健保署核定為準，系統算不出來 —— 所以每個人
    # 都要有一格可以自己填。存的地方就是既有的「代扣補充保費」加減項，
    # 這樣薪資清冊、薪資單、轉帳表全部自動跟著走，不用再開一條路。
    # 同一個人可能在「加減項」頁也登過一筆，所以要加總而不是取其中一筆
    withheld: dict[int, Decimal] = {}
    for a in db.scalars(select(Adjustment).where(
            Adjustment.period_id == pid,
            Adjustment.kind == "代扣補充保費")).all():
        withheld[a.employee_id] = withheld.get(a.employee_id, Decimal(0)) \
            - Decimal(a.amount or 0)
    return tpl(request).TemplateResponse("supplement.html", ctx(
        request, db, p=p, lines=lines, rec=rec, withheld=withheld,
        withheld_total=sum(withheld.values(), Decimal(0))))


@router.post("/supplement/fees")
async def supplement_fees(pid: int, request: Request,
                          db: Session = Depends(get_session)):
    """把每個人的「實際扣繳補充保費」一次存起來。

    寫進 Adjustment 的「代扣補充保費」（減項一律存負數）。填 0 或空白
    就把那一筆刪掉，不會留下一堆 0 元的紀錄。
    """
    p = _period(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    if p.locked:
        flash(request, "期間已鎖定，請先解除鎖定", "err")
        return RedirectResponse(f"/periods/{pid}/supplement", 303)

    form = await request.form()
    # 同一人可能有多筆（例如「加減項」頁也登過），一律收斂成一筆，
    # 否則畫面顯示的是加總、存回去卻只改到其中一筆，數字就對不起來了
    existing: dict[int, list[Adjustment]] = {}
    for a in db.scalars(select(Adjustment).where(
            Adjustment.period_id == pid,
            Adjustment.kind == "代扣補充保費")).all():
        existing.setdefault(a.employee_id, []).append(a)

    changed = 0
    for emp in payroll_svc.eligible_employees(db, p):
        raw = (form.get(f"fee_{emp.id}") or "").strip().replace(",", "")
        try:
            amount = abs(Decimal(raw or 0))     # 畫面上填正數，存負數
        except InvalidOperation:
            continue
        rows = existing.get(emp.id, [])
        for extra in rows[1:]:                  # 多出來的重複紀錄先清掉
            db.delete(extra)
            changed += 1
        row = rows[0] if rows else None
        if amount == 0:
            if row is not None:
                db.delete(row)
                changed += 1
        elif row is None:
            db.add(Adjustment(period_id=pid, employee_id=emp.id,
                              kind="代扣補充保費", amount=-amount,
                              note="補充保費頁登錄"))
            changed += 1
        elif Decimal(row.amount or 0) != -amount:
            row.amount = -amount
            row.note = "補充保費頁登錄"
            changed += 1
    db.flush()
    flash(request, f"已更新 {changed} 筆補充保費。要反映到薪資清冊，"
                   f"請回清冊按「重新試算」。" if changed else "沒有變更")
    return RedirectResponse(f"/periods/{pid}/supplement", 303)


@router.post("/supplement")
async def supplement_save(pid: int, request: Request,
                          db: Session = Depends(get_session)):
    p = _period(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)
    if p.locked:
        flash(request, "期間已鎖定，請先解除鎖定", "err")
        return RedirectResponse(f"/periods/{pid}/supplement", 303)
    rec = db.scalars(select(SupplementPayment)
                     .where(SupplementPayment.period_id == pid)).first()
    if rec:
        form = await request.form()
        raw = (form.get("paid") or "0").strip().replace(",", "")
        try:
            rec.paid = Decimal(raw or 0)
        except Exception:
            rec.paid = Decimal(0)
        pd = (form.get("paid_date") or "").strip()
        try:
            rec.paid_date = dt.date.fromisoformat(pd) if pd else None
        except ValueError:
            rec.paid_date = None
        rec.note = (form.get("note") or "").strip() or None
        db.flush()
        flash(request, "已更新繳款紀錄")
    return RedirectResponse(f"/periods/{pid}/supplement", 303)


# ═══════════════════════════════════════════════════════════════════
#  Excel 匯出
# ═══════════════════════════════════════════════════════════════════

def _xlsx(content: bytes, filename: str) -> Response:
    from urllib.parse import quote
    return Response(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f"attachment; filename*=UTF-8''{quote(filename)}"})


@router.get("/export/{what}")
def export(pid: int, what: str, request: Request,
           db: Session = Depends(get_session)):
    p = _period(db, pid)
    if p is None:
        return RedirectResponse("/periods", 303)

    builders = {
        "payroll": (excel_export.payroll_book, f"薪資清冊_{p.label}.xlsx"),
        "transfer": (excel_export.transfer_book, f"薪資轉帳表_{p.label}.xlsx"),
        "insurance": (excel_export.insurance_book, f"勞健保勞退明細_{p.label}.xlsx"),
        "accountant": (excel_export.accountant_book, f"薪資-給會計師_{p.year}.xlsx"),
        "attendance": (excel_export.attendance_book, f"出勤加班核算_{p.label}.xlsx"),
    }
    if what not in builders:
        flash(request, "不支援的匯出格式", "err")
        return RedirectResponse(f"/periods/{pid}/payroll", 303)

    builder, filename = builders[what]
    return _xlsx(builder(db, p), filename)
