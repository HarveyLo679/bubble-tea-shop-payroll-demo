# -*- coding: utf-8 -*-
"""員工主檔、眷屬、薪資異動、特別休假。"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import (AnnualLeave, Dependant, Employee, PayPeriod, PayrollLine,
                      RateSet, SalaryBase, SalaryChange)
from ..services import leave as leave_svc
from ..services.insurance import (bracket_amount, calc_health, calc_labor,
                                  calc_pension, covered_days)
from .core import ctx, flash, tpl

router = APIRouter(prefix="/employees")

TITLES = ["", "店長", "儲備幹部", "雇主"]
HEALTH_ROLES = ["B.員工", "A.雇主", "C.眷屬", "不投保"]
EMPLOYMENT_TYPES = ["計時", "正職"]


def _d(raw) -> dt.date | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        return None


def _dec(raw, default=Decimal(0)) -> Decimal:
    raw = (raw or "").strip().replace(",", "")
    if not raw:
        return default
    try:
        return Decimal(raw)
    except InvalidOperation:
        return default


def _f(raw, default=0.0) -> float:
    raw = (raw or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _int(raw) -> int | None:
    """投保金額欄位。空白或看不懂的輸入一律回 None（＝自動查表）。

    不能直接用 int()：主管打「29,500」「29500.0」，甚至瀏覽器允許的
    「1e5」，都會讓整頁 500、辛苦填的資料全部消失。
    """
    raw = (raw or "").strip().replace(",", "").replace("，", "")
    if not raw:
        return None
    try:
        value = int(Decimal(raw))
    except (InvalidOperation, ValueError):
        return None
    return value or None


def _preview_period(db: Session):
    """試算要用哪個月份：有薪資期間就用最新的那個，否則用今天。

    員工列表、員工詳細頁、薪資清冊都走這個，三邊才會是同一個月份。
    """
    period = db.scalars(select(PayPeriod)
                        .order_by(PayPeriod.year.desc(), PayPeriod.month.desc())
                        .limit(1)).first()
    if period:
        return period, period.year, period.month
    today = dt.date.today()
    return None, today.year, today.month


def _preview_period_for(db: Session, emp: Employee, month: str, periods):
    """員工詳細頁要試算哪個月份。

    網址有帶 ?month=YYYY-MM 就照它。沒帶的話：
      · 已離職的人 → 挑他**最後一個還在職的期間**
        （離職三個月的人還顯示這個月的保費，只會讓人以為系統壞了）
      · 其他人     → 最新的期間
    """
    if month:
        try:
            y, m = (int(x) for x in month.split("-")[:2])
        except ValueError:
            y = m = 0
        if 1 <= m <= 12:
            hit = next((p for p in periods if p.year == y and p.month == m), None)
            return hit, y, m

    if emp.resigned_on:
        for p in periods:                      # periods 已由新到舊排序
            if covered_days(p.year, p.month, emp.hired_on, emp.resigned_on) > 0:
                return p, p.year, p.month

    return _preview_period(db)


# ═══════════════════════════════════════════════════════════════════

@router.get("")
def index(request: Request, q: str = "", show: str = "active",
          db: Session = Depends(get_session)):
    stmt = select(Employee)
    if show == "active":
        stmt = stmt.where(Employee.active.is_(True))
    elif show == "left":
        stmt = stmt.where(Employee.active.is_(False))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Employee.name.like(like), Employee.code.like(like)))
    rows = db.scalars(stmt.order_by(Employee.active.desc(), Employee.code)).all()

    # 這裡一定要跟薪資清冊走同一條路：同一個期間、同一組費率、
    # 同樣的 calc_labor / calc_health。以前是自己呼叫 bracket_amount 又漏傳
    # use_minimum，也沒看加退保日，結果畫面和清冊對不起來。
    period, pv_year, pv_month = _preview_period(db)
    rates = db.get(RateSet, period.rate_set_id) if period and period.rate_set_id else None
    if rates is None:
        rates = db.scalars(select(RateSet).order_by(RateSet.year.desc()).limit(1)).first()

    enriched = []
    for e in rows:
        labor = health = None
        if rates:
            labor = calc_labor(db, rates, e, pv_year, pv_month)
            health = calc_health(db, rates, e, pv_year, pv_month)
        enriched.append({"e": e, "labor": labor, "health": health})

    return tpl(request).TemplateResponse("employees.html", ctx(
        request, db, rows=enriched, q=q, show=show, rates=rates,
        month_label=f"{pv_year}年{pv_month:02d}月"))


@router.get("/new")
def new_form(request: Request, db: Session = Depends(get_session)):
    grades = db.scalars(select(SalaryBase)
                        .where(SalaryBase.category == "pay_grade")).all()
    sup = db.scalars(select(SalaryBase)
                     .where(SalaryBase.category == "supervisor")).all()
    allow = {r.key: r for r in db.scalars(
        select(SalaryBase).where(SalaryBase.category == "allowance")).all()}
    suggested = dt.date.today().strftime("%Y%m") + "01"
    return tpl(request).TemplateResponse("employee_form.html", ctx(
        request, db, emp=None, grades=grades, supervisors=sup, allowances=allow,
        titles=TITLES, health_roles=HEALTH_ROLES, types=EMPLOYMENT_TYPES,
        suggested_code=suggested))


# ═══════════════════════════════════════════════════════════════════
#  班表暱稱：一頁填完
# ═══════════════════════════════════════════════════════════════════
#
# 班表上寫的是平常叫的稱呼，不是名冊上的全名。以前只能一個一個點進員工
# 編輯頁去填，二十幾個人要點二十幾次，中間漏一個就整列匯不進來 ——
# 而且匯入時只會說「查無對應員工」，不會說你漏了誰。
#
# 離職的人**一定要一起列出來**：一份年度班表裡有年中離職的人，只看在職
# 名單會少掉好幾個，照樣匯不進來。
#
# 註冊位置必須在 /{emp_id} 前面，否則 FastAPI 會把 nicknames 當成員工 id。

@router.get("/nicknames")
def nicknames_form(request: Request, db: Session = Depends(get_session)):
    rows = db.scalars(select(Employee).order_by(
        Employee.active.desc(), Employee.code)).all()
    return tpl(request).TemplateResponse("employee_nicknames.html", ctx(
        request, db, rows=rows,
        filled=sum(1 for e in rows if (e.nickname or "").strip())))


@router.post("/nicknames")
async def nicknames_save(request: Request, db: Session = Depends(get_session)):
    form = await request.form()
    rows = db.scalars(select(Employee)).all()

    # 先算出「這次送上來的整份名單」再寫，才有辦法在寫之前就發現撞名。
    # 撞名不是純理論：兩個人都填「小豪」的話，匯入器會靜靜地把班全排給
    # 其中一個，另一個整個月空白，而且不會有任何訊息。
    want: dict[int, str | None] = {}
    for e in rows:
        raw = (form.get(f"nick_{e.id}") or "").strip()
        want[e.id] = raw or None

    seen: dict[str, int] = {}
    clashes: list[str] = []
    for emp_id, nick in want.items():
        if not nick:
            continue
        if nick in seen:
            clashes.append(nick)
        seen[nick] = emp_id
    if clashes:
        flash(request, "這些暱稱有兩個人以上在用，整份都沒有存："
              + "、".join(sorted(set(clashes))) + "。"
              "暱稱是匯入班表唯一的對應依據，重複的話班會被排給其中一個人，"
              "另一個整個月空白而且不會有提示", "err")
        return RedirectResponse("/employees/nicknames", 303)

    changed = 0
    for e in rows:
        if (e.nickname or None) != want[e.id]:
            e.nickname = want[e.id]
            changed += 1
    db.flush()
    flash(request, f"已更新 {changed} 位人員的班表暱稱" if changed else "沒有變更")
    return RedirectResponse("/employees/nicknames", 303)


@router.get("/{emp_id}")
def detail(emp_id: int, request: Request, month: str = "",
           db: Session = Depends(get_session)):
    emp = db.get(Employee, emp_id)
    if emp is None:
        return RedirectResponse("/employees", 303)

    # 試算哪個月份：畫面上可以切換（?month=YYYY-MM），沒指定就挑合理的預設。
    # 一定要把月份顯示出來 —— 月中到職的人，投保天數會因為看的是哪個月而不同
    # （7/2 到職：7 月 29 天、8 月 30 天），不寫清楚會看不出來。
    periods = db.scalars(select(PayPeriod)
                         .order_by(PayPeriod.year.desc(),
                                   PayPeriod.month.desc())).all()
    period, pv_year, pv_month = _preview_period_for(db, emp, month, periods)
    rates = db.get(RateSet, period.rate_set_id) if period and period.rate_set_id else None
    if rates is None:
        rates = db.scalars(select(RateSet).order_by(RateSet.year.desc()).limit(1)).first()
    preview = None
    if rates:
        labor = calc_labor(db, rates, emp, pv_year, pv_month)
        health = calc_health(db, rates, emp, pv_year, pv_month)
        pension = calc_pension(db, rates, emp, pv_year, pv_month, labor.days)
        preview = {"labor": labor, "health": health, "pension": pension,
                   "year": rates.year, "month_label": f"{pv_year}年{pv_month:02d}月",
                   "from_period": period is not None,
                   "selected": f"{pv_year}-{pv_month:02d}",
                   "periods": periods,
                   "employed": covered_days(pv_year, pv_month,
                                            emp.hired_on, emp.resigned_on) > 0}

    leave_svc.sync_entitlements(db, emp)
    entitlements = db.scalars(
        select(AnnualLeave).where(AnnualLeave.employee_id == emp.id)
        .order_by(AnnualLeave.period_start.desc())).all()

    history = db.execute(
        select(PayrollLine).where(PayrollLine.employee_id == emp.id)
        .order_by(PayrollLine.period_id.desc()).limit(12)).scalars().all()

    return tpl(request).TemplateResponse("employee_detail.html", ctx(
        request, db, emp=emp, preview=preview, entitlements=entitlements,
        history=history))


@router.get("/{emp_id}/edit")
def edit_form(emp_id: int, request: Request, db: Session = Depends(get_session)):
    emp = db.get(Employee, emp_id)
    if emp is None:
        return RedirectResponse("/employees", 303)
    grades = db.scalars(select(SalaryBase)
                        .where(SalaryBase.category == "pay_grade")).all()
    sup = db.scalars(select(SalaryBase)
                     .where(SalaryBase.category == "supervisor")).all()
    allow = {r.key: r for r in db.scalars(
        select(SalaryBase).where(SalaryBase.category == "allowance")).all()}
    return tpl(request).TemplateResponse("employee_form.html", ctx(
        request, db, emp=emp, grades=grades, supervisors=sup, allowances=allow,
        titles=TITLES, health_roles=HEALTH_ROLES, types=EMPLOYMENT_TYPES,
        suggested_code=emp.code))


@router.post("/save")
async def save(request: Request, db: Session = Depends(get_session)):
    form = await request.form()
    emp_id = (form.get("id") or "").strip()
    emp = db.get(Employee, int(emp_id)) if emp_id.isdigit() else None
    creating = emp is None

    code = (form.get("code") or "").strip()
    name = (form.get("name") or "").strip()
    if not code or not name:
        flash(request, "員工編號與姓名為必填", "err")
        return RedirectResponse("/employees/new" if creating
                                else f"/employees/{emp_id}/edit", 303)

    dup = db.scalars(select(Employee).where(Employee.code == code)).first()
    if dup and (creating or dup.id != emp.id):
        flash(request, f"員工編號 {code} 已被使用", "err")
        return RedirectResponse("/employees/new" if creating
                                else f"/employees/{emp_id}/edit", 303)

    if creating:
        emp = Employee(code=code, name=name)
        db.add(emp)

    before = {"hourly_rate": emp.hourly_rate, "base_monthly": emp.base_monthly,
              "employment_type": emp.employment_type}

    emp.code, emp.name = code, name
    # 班表上寫的稱呼，匯入排班表時用來對人。兩個人撞名的話匯入器會靜靜地
    # 把班排給其中一個，另一個整個月空白 —— 所以這裡和「班表暱稱」那一頁
    # 一樣要擋下來，只擋一邊等於沒擋。
    nickname = (form.get("nickname") or "").strip() or None
    if nickname:
        clash = db.scalars(select(Employee).where(
            Employee.nickname == nickname)).first()
        if clash is not None and (creating or clash.id != emp.id):
            flash(request, f"班表暱稱「{nickname}」已經有人在用"
                           f"（{clash.code}），請換一個", "err")
            return RedirectResponse("/employees/new" if creating
                                    else f"/employees/{emp_id}/edit", 303)
    emp.nickname = nickname
    emp.employment_type = form.get("employment_type") or "計時"
    emp.title = (form.get("title") or "").strip() or None
    emp.hired_on = _d(form.get("hired_on"))
    emp.resigned_on = _d(form.get("resigned_on"))
    emp.converted_fulltime_on = _d(form.get("converted_fulltime_on"))

    emp.national_id = (form.get("national_id") or "").strip().upper() or None
    emp.birth_date = _d(form.get("birth_date"))
    emp.gender = (form.get("gender") or "").strip() or None
    emp.education = (form.get("education") or "").strip() or None
    emp.domicile = (form.get("domicile") or "").strip() or None
    emp.address = (form.get("address") or "").strip() or None
    emp.phone = (form.get("phone") or "").strip() or None
    emp.emergency_contact = (form.get("emergency_contact") or "").strip() or None
    emp.bank_account = (form.get("bank_account") or "").strip() or None

    emp.base_monthly = _dec(form.get("base_monthly"))
    emp.hourly_rate = _dec(form.get("hourly_rate"))
    emp.hours_per_day = _f(form.get("hours_per_day"))
    emp.days_per_week = _f(form.get("days_per_week"))
    emp.attendance_allowance = _dec(form.get("attendance_allowance"))
    emp.overtime_allowance = _dec(form.get("overtime_allowance"))
    emp.supervisor_allowance = _dec(form.get("supervisor_allowance"))
    emp.shift_allowance = _dec(form.get("shift_allowance"))

    emp.labor_insured = form.get("labor_insured") == "1"
    emp.employment_insured = form.get("employment_insured") == "1"
    emp.occupational_insured = form.get("occupational_insured") == "1"
    emp.insured_on = _d(form.get("insured_on"))
    emp.uninsured_on = _d(form.get("uninsured_on"))
    emp.labor_salary_override = _int(form.get("labor_salary_override"))
    emp.occupational_salary_override = _int(form.get("occupational_salary_override"))
    emp.occupational_insured_on = _d(form.get("occupational_insured_on"))
    emp.occupational_uninsured_on = _d(form.get("occupational_uninsured_on"))
    emp.use_minimum_bracket = form.get("use_minimum_bracket") == "1"
    emp.mild_disability = form.get("mild_disability") == "1"
    emp.per_minute_pay = form.get("per_minute_pay") == "1"

    emp.health_role = form.get("health_role") or "B.員工"
    emp.health_insured_on = _d(form.get("health_insured_on"))
    emp.health_uninsured_on = _d(form.get("health_uninsured_on"))
    emp.health_salary_override = _int(form.get("health_salary_override"))
    emp.health_no_self_pay = form.get("health_no_self_pay") == "1"
    emp.health_no_self_pay_reason = \
        (form.get("health_no_self_pay_reason") or "").strip() or None

    emp.pension_enrolled = form.get("pension_enrolled") == "1"
    emp.pension_self_rate = min(0.06, max(0.0, _f(form.get("pension_self_rate")) / 100))
    emp.pension_salary_override = _int(form.get("pension_salary_override"))
    emp.pension_insured_on = _d(form.get("pension_insured_on"))
    emp.pension_uninsured_on = _d(form.get("pension_uninsured_on"))

    emp.special_status = (form.get("special_status") or "").strip() or None
    emp.note = (form.get("note") or "").strip() or None
    emp.active = form.get("active") == "1"
    db.flush()

    # 薪資有變動 → 自動留下異動紀錄
    if not creating:
        for field, label in (("hourly_rate", "時薪"), ("base_monthly", "底薪"),
                             ("employment_type", "任用類別")):
            old, new = before[field], getattr(emp, field)
            if str(old) != str(new):
                db.add(SalaryChange(employee_id=emp.id,
                                    effective_from=dt.date.today(),
                                    field=label, old_value=str(old),
                                    new_value=str(new), note="於員工資料頁修改"))
    db.flush()
    flash(request, f"已{'新增' if creating else '更新'}員工 {emp.name}")
    return RedirectResponse(f"/employees/{emp.id}", 303)


# ── 眷屬 ─────────────────────────────────────────────────────────

@router.post("/{emp_id}/dependants")
async def dependant_add(emp_id: int, request: Request,
                        db: Session = Depends(get_session)):
    form = await request.form()
    name = (form.get("name") or "").strip()
    if not name:
        flash(request, "請輸入眷屬姓名", "err")
        return RedirectResponse(f"/employees/{emp_id}", 303)
    db.add(Dependant(employee_id=emp_id, name=name,
                     national_id=(form.get("national_id") or "").strip().upper() or None,
                     relation=(form.get("relation") or "").strip() or None,
                     birth_date=_d(form.get("birth_date")),
                     insured_on=_d(form.get("insured_on")),
                     uninsured_on=_d(form.get("uninsured_on")),
                     note=(form.get("note") or "").strip() or None))
    db.flush()
    flash(request, f"已新增眷屬 {name}")
    return RedirectResponse(f"/employees/{emp_id}", 303)


@router.post("/{emp_id}/dependants/{dep_id}/delete")
def dependant_delete(emp_id: int, dep_id: int, request: Request,
                     db: Session = Depends(get_session)):
    dep = db.get(Dependant, dep_id)
    if dep and dep.employee_id == emp_id:
        db.delete(dep)
        db.flush()
        flash(request, "已刪除眷屬")
    return RedirectResponse(f"/employees/{emp_id}", 303)


# ── 特休 ─────────────────────────────────────────────────────────

@router.post("/{emp_id}/annual-leave/{al_id}")
async def annual_leave_save(emp_id: int, al_id: int, request: Request,
                            db: Session = Depends(get_session)):
    al = db.get(AnnualLeave, al_id)
    if al and al.employee_id == emp_id:
        form = await request.form()
        al.used_hours = _f(form.get("used_hours"))
        al.cashed_hours = _f(form.get("cashed_hours"))
        al.cashed_amount = _dec(form.get("cashed_amount"))
        al.note = (form.get("note") or "").strip() or None
        db.flush()
        flash(request, "特休紀錄已更新")
    return RedirectResponse(f"/employees/{emp_id}", 303)
