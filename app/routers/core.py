# -*- coding: utf-8 -*-
"""首頁與設定：級距與費率、假別、獎金規則、薪資基礎、假日認定、備份。"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..db import backup, get_session
from ..services import policy as policy_svc
from ..models import (BonusRule, BonusSetting, Bracket, Company, Employee,
                      Holiday, LeaveType, PayPeriod, PayrollLine, Policy,
                      RateSet, SalaryBase)

router = APIRouter()


class _Renderer:
    """薄包裝，讓各 router 維持 `tpl(request).TemplateResponse(name, ctx)` 的寫法。

    Starlette 新版的 TemplateResponse 第一個位置參數已改成 request，
    這裡統一用關鍵字參數呼叫，避免相依版本差異。
    """

    __slots__ = ("request",)

    def __init__(self, request: Request):
        self.request = request

    def TemplateResponse(self, name: str, context: dict, **kw):
        from ..main import templates
        context.setdefault("request", self.request)
        return templates.TemplateResponse(request=self.request, name=name,
                                          context=context, **kw)


def tpl(request: Request) -> _Renderer:
    return _Renderer(request)


def flash(request: Request, message: str, kind: str = "ok"):
    request.session.setdefault("flash", []).append({"kind": kind, "text": message})


def ctx(request: Request, db: Session, **extra) -> dict:
    msgs = request.session.pop("flash", [])
    base = {"request": request, "flash": msgs,
            "company": db.scalars(select(Company)).first(),
            "periods": db.scalars(select(PayPeriod)
                                  .order_by(PayPeriod.year.desc(),
                                            PayPeriod.month.desc())).all()}
    base.update(extra)
    return base


# ═══════════════════════════════════════════════════════════════════
#  首頁
# ═══════════════════════════════════════════════════════════════════

@router.get("/")
def dashboard(request: Request, db: Session = Depends(get_session)):
    today = dt.date.today()
    period = db.scalars(select(PayPeriod)
                        .order_by(PayPeriod.year.desc(), PayPeriod.month.desc())
                        .limit(1)).first()

    active = db.scalars(select(Employee).where(Employee.active.is_(True))
                        .order_by(Employee.code)).all()
    counts = {
        "active": len(active),
        "fulltime": sum(1 for e in active if e.is_fulltime),
        "parttime": sum(1 for e in active if not e.is_fulltime),
        "left": db.scalar(select(func.count()).select_from(Employee)
                          .where(Employee.active.is_(False))),
    }

    # 待辦提醒
    todos = []
    rate_years = db.scalars(select(RateSet.year).order_by(RateSet.year.desc())).all()
    current_roc = today.year - 1911
    if current_roc not in rate_years:
        todos.append({"kind": "warn",
                      "text": f"尚未建立民國 {current_roc} 年度的級距與費率表",
                      "url": "/settings/rates"})

    for e in active:
        if not e.name or e.name.startswith("員工#"):
            todos.append({"kind": "warn", "text": f"員工 {e.code} 尚未填寫姓名",
                          "url": f"/employees/{e.id}"})
        if e.resigned_on and e.resigned_on < today:
            todos.append({"kind": "warn",
                          "text": f"{e.name} 離職日為 {e.resigned_on}，仍標記為在職，"
                                  f"請取消「在職中」勾選",
                          "url": f"/employees/{e.id}/edit"})
        if e.labor_insured and not e.insured_on:
            todos.append({"kind": "warn", "text": f"{e.name} 有投保勞保但未填加保日期，"
                                                  f"保費會算成 0",
                          "url": f"/employees/{e.id}/edit"})
        # 職保沒有年齡上限，受僱勞工一律強制納保（雇主本人除外）
        if not e.occupational_insured and e.title != "雇主" \
                and "雇主" not in (e.special_status or "") \
                and "合夥" not in (e.special_status or ""):
            todos.append({"kind": "warn",
                          "text": f"{e.name} 未投保職災保險。職保沒有年齡上限，"
                                  f"受僱勞工一律強制納保，請確認",
                          "url": f"/employees/{e.id}/edit"})
        if not e.national_id:
            todos.append({"kind": "info", "text": f"{e.name} 缺身分證字號",
                          "url": f"/employees/{e.id}"})
        if not e.bank_account:
            todos.append({"kind": "info", "text": f"{e.name} 缺薪資帳號，無法列入轉帳表",
                          "url": f"/employees/{e.id}"})
    todos = todos[:12]

    summary = None
    if period:
        lines = db.scalars(select(PayrollLine)
                           .where(PayrollLine.period_id == period.id)).all()
        if lines:
            summary = {
                "count": len(lines),
                "gross": sum(Decimal(l.gross_fulltime or 0) + Decimal(l.gross_parttime or 0)
                             for l in lines),
                "transfer": sum(Decimal(l.transfer_amount or 0) for l in lines),
                "employer": sum(Decimal(l.employer_labor or 0) + Decimal(l.employer_health or 0)
                                + Decimal(l.employer_pension or 0) for l in lines),
            }

    return tpl(request).TemplateResponse("dashboard.html", ctx(
        request, db, counts=counts, period=period, summary=summary, todos=todos))


# ═══════════════════════════════════════════════════════════════════
#  級距與費率
# ═══════════════════════════════════════════════════════════════════

@router.get("/settings/rates")
def rates_page(request: Request, year: int | None = None,
               kind: str = "labor", db: Session = Depends(get_session)):
    years = db.scalars(select(RateSet).order_by(RateSet.year.desc())).all()
    current = None
    if year:
        current = db.scalars(select(RateSet).where(RateSet.year == year)).first()
    if current is None and years:
        current = years[0]

    brackets = []
    if current:
        brackets = db.scalars(
            select(Bracket).where(Bracket.rate_set_id == current.id,
                                  Bracket.kind == kind)
            .order_by(Bracket.min_salary)).all()

    return tpl(request).TemplateResponse("settings_rates.html", ctx(
        request, db, years=years, current=current, kind=kind, brackets=brackets,
        kinds=[("labor", "勞保投保薪資"), ("occupational", "職災保險"),
               ("health", "健保投保金額"), ("pension", "勞退月提繳工資")]))


@router.post("/settings/rates/{rate_set_id}/save")
async def rates_save(rate_set_id: int, request: Request,
                     db: Session = Depends(get_session)):
    rs = db.get(RateSet, rate_set_id)
    if rs is None:
        flash(request, "找不到該年度費率", "err")
        return RedirectResponse("/settings/rates", 303)

    form = await request.form()
    fields = ["labor_ordinary_rate", "employment_rate", "labor_employee_share",
              "labor_employer_share", "labor_gov_share", "occupational_rate",
              "wage_arrears_rate", "health_rate", "health_employee_share",
              "health_employer_share", "health_gov_share", "health_avg_dependants",
              "pension_employer_rate", "supplement_rate", "tax_free_ot_hours"]
    for f in fields:
        raw = (form.get(f) or "").strip()
        if raw:
            try:
                setattr(rs, f, float(raw))
            except ValueError:
                pass
    cap = (form.get("health_max_billed_dependants") or "").strip()
    if cap.isdigit():
        rs.health_max_billed_dependants = int(cap)
    rs.note = (form.get("note") or "").strip() or None
    db.flush()
    flash(request, f"民國 {rs.year} 年度費率已更新")
    return RedirectResponse(f"/settings/rates?year={rs.year}", 303)


@router.post("/settings/rates/new")
async def rates_new(request: Request, db: Session = Depends(get_session)):
    """新增年度：複製上一年的費率與四張級距表，再上去改。"""
    form = await request.form()
    try:
        year = int(form.get("year"))
    except (TypeError, ValueError):
        flash(request, "請輸入正確的民國年", "err")
        return RedirectResponse("/settings/rates", 303)

    if db.scalars(select(RateSet).where(RateSet.year == year)).first():
        flash(request, f"民國 {year} 年度已存在", "err")
        return RedirectResponse(f"/settings/rates?year={year}", 303)

    source = db.scalars(select(RateSet).order_by(RateSet.year.desc()).limit(1)).first()
    rs = RateSet(year=year, effective_from=dt.date(year + 1911, 1, 1),
                 note=f"由民國 {source.year} 年複製" if source else None)
    if source:
        for f in ["labor_ordinary_rate", "employment_rate", "labor_employee_share",
                  "labor_employer_share", "labor_gov_share", "occupational_rate",
                  "wage_arrears_rate", "health_rate", "health_employee_share",
                  "health_employer_share", "health_gov_share",
                  "health_avg_dependants", "health_max_billed_dependants",
                  "pension_employer_rate", "supplement_rate",
                  "supplement_threshold_multiple", "tax_free_ot_hours"]:
            setattr(rs, f, getattr(source, f))
    db.add(rs)
    db.flush()

    if source:
        for b in db.scalars(select(Bracket)
                            .where(Bracket.rate_set_id == source.id)).all():
            db.add(Bracket(rate_set_id=rs.id, kind=b.kind, grade=b.grade,
                           min_salary=b.min_salary, max_salary=b.max_salary,
                           amount=b.amount, part_time=b.part_time))
    db.flush()
    flash(request, f"已建立民國 {year} 年度，級距表複製自 {source.year if source else '無'} 年，"
                   f"請依勞動部／健保署最新公告調整")
    return RedirectResponse(f"/settings/rates?year={year}", 303)


@router.post("/settings/brackets/{rate_set_id}/{kind}")
async def brackets_replace(rate_set_id: int, kind: str, request: Request,
                           db: Session = Depends(get_session)):
    """整批貼上級距表。每行格式：級別,月薪資下限,月投保金額。"""
    form = await request.form()
    raw = (form.get("data") or "").strip()
    if not raw:
        flash(request, "沒有貼上任何資料", "err")
        return RedirectResponse(f"/settings/rates?year=&kind={kind}", 303)

    rows, errors = [], []
    for i, line in enumerate(raw.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.replace("\t", ",").split(",")]
        if len(parts) < 3:
            errors.append(f"第 {i} 行欄位不足")
            continue
        try:
            grade = parts[0]
            lo = int("".join(c for c in parts[1] if c.isdigit()) or 0)
            amount = int("".join(c for c in parts[2] if c.isdigit()) or 0)
        except ValueError:
            errors.append(f"第 {i} 行數字格式錯誤")
            continue
        if amount <= 0:
            errors.append(f"第 {i} 行投保金額必須大於 0")
            continue
        rows.append(Bracket(rate_set_id=rate_set_id, kind=kind, grade=grade,
                            min_salary=lo, amount=amount))

    if errors:
        flash(request, "匯入失敗：" + "；".join(errors[:5]), "err")
    elif rows:
        db.execute(delete(Bracket).where(Bracket.rate_set_id == rate_set_id,
                                         Bracket.kind == kind))
        db.add_all(rows)
        db.flush()
        flash(request, f"已更新 {len(rows)} 級")

    rs = db.get(RateSet, rate_set_id)
    return RedirectResponse(
        f"/settings/rates?year={rs.year if rs else ''}&kind={kind}", 303)


# ═══════════════════════════════════════════════════════════════════
#  假別 / 獎金 / 薪資基礎
# ═══════════════════════════════════════════════════════════════════

@router.get("/settings/leave-types")
def leave_types_page(request: Request, db: Session = Depends(get_session)):
    rows = db.scalars(select(LeaveType).order_by(LeaveType.id)).all()
    return tpl(request).TemplateResponse("settings_leave.html",
                                         ctx(request, db, rows=rows))


@router.post("/settings/leave-types/{lt_id}")
async def leave_type_save(lt_id: int, request: Request,
                          db: Session = Depends(get_session)):
    lt = db.get(LeaveType, lt_id)
    if lt:
        form = await request.form()
        lt.keeps_attendance_bonus = form.get("keeps") == "1"
        try:
            lt.pay_ratio = float(form.get("pay_ratio") or lt.pay_ratio)
        except ValueError:
            pass
        lt.active = form.get("active") == "1"
        db.flush()
        flash(request, f"假別「{lt.code}」已更新")
    return RedirectResponse("/settings/leave-types", 303)


@router.get("/settings/bonus")
def bonus_page(request: Request, db: Session = Depends(get_session)):
    # 同一種獎金可能有好幾版級距（規則改過），依生效年月分組顯示 ——
    # 不分開的話畫面上會出現兩套重疊的營業額區間，看起來像壞掉。
    rules = {}
    for k in ("manager", "target", "zero_review"):
        rows = db.scalars(select(BonusRule).where(BonusRule.kind == k)
                          .order_by(BonusRule.effective_ym,
                                    BonusRule.min_revenue)).all()
        groups: dict[int, list] = {}
        for r in rows:
            groups.setdefault(r.effective_ym or 0, []).append(r)
        rules[k] = sorted(groups.items())
    settings = db.scalars(select(BonusSetting)).all()
    return tpl(request).TemplateResponse("settings_bonus.html", ctx(
        request, db, rules=rules, settings=settings))


@router.post("/settings/bonus")
async def bonus_save(request: Request, db: Session = Depends(get_session)):
    form = await request.form()
    for s in db.scalars(select(BonusSetting)).all():
        raw = (form.get(f"set_{s.key}") or "").strip()
        if raw:
            try:
                s.value = float(raw)
            except ValueError:
                pass
    for r in db.scalars(select(BonusRule)).all():
        for field, caster in (("pct", float), ("amount", int),
                              ("min_revenue", int), ("max_revenue", int)):
            raw = (form.get(f"r{r.id}_{field}") or "").strip()
            if raw:
                try:
                    setattr(r, field, caster(raw))
                except ValueError:
                    pass
    db.flush()
    flash(request, "獎金規則已更新")
    return RedirectResponse("/settings/bonus", 303)


@router.get("/settings/salary-base")
def salary_base_page(request: Request, db: Session = Depends(get_session)):
    rows = db.scalars(select(SalaryBase).order_by(SalaryBase.category,
                                                  SalaryBase.id)).all()
    grouped: dict[str, list] = {}
    for r in rows:
        grouped.setdefault(r.category, []).append(r)
    labels = {"pay_grade": "底薪級別", "allowance": "津貼",
              "supervisor": "主管加給", "deduction": "應代扣項目"}
    return tpl(request).TemplateResponse("settings_salary_base.html", ctx(
        request, db, grouped=grouped, labels=labels))


@router.post("/settings/salary-base")
async def salary_base_save(request: Request, db: Session = Depends(get_session)):
    form = await request.form()
    for r in db.scalars(select(SalaryBase)).all():
        for field in ("monthly", "hourly"):
            raw = (form.get(f"s{r.id}_{field}") or "").strip()
            if raw:
                try:
                    setattr(r, field, Decimal(raw))
                except Exception:
                    pass
        note = form.get(f"s{r.id}_note")
        if note is not None:
            r.note = note.strip() or None
    db.flush()
    flash(request, "薪資基礎已更新")
    return RedirectResponse("/settings/salary-base", 303)


# ═══════════════════════════════════════════════════════════════════
#  假日認定
# ═══════════════════════════════════════════════════════════════════

@router.get("/settings/policy")
def policy_page(request: Request, db: Session = Depends(get_session)):
    policy_svc.ensure_defaults(db)
    # 底線開頭的是系統自己用的（例如已套用的改版編號），不給主管看
    rows = [r for r in db.scalars(select(Policy).order_by(Policy.id)).all()
            if not r.key.startswith('_')]
    return tpl(request).TemplateResponse("settings_policy.html",
                                         ctx(request, db, rows=rows))


@router.post("/settings/policy")
async def policy_save(request: Request, db: Session = Depends(get_session)):
    form = await request.form()
    problems: list[str] = []
    changed = 0
    for row in db.scalars(select(Policy)).all():
        raw = (form.get(f"p_{row.key}") or "").strip()
        if not raw:
            continue
        try:
            value = float(raw)
        except ValueError:
            problems.append(f"「{row.label or row.key}」不是數字，沒有存進去")
            continue
        # 超出範圍就整格不收，而且要說出來。以前是靜靜吃掉例外，主管填了
        # 一個會把系統弄掛的值（例如取整分鐘填 0），畫面還是回「已更新」。
        bad = policy_svc.range_problem(row.key, value)
        if bad:
            problems.append(bad)
            continue
        if row.value != value:
            row.value = value
            changed += 1
    db.flush()
    for w in problems:
        flash(request, w, "err")
    if changed:
        flash(request, f"已更新 {changed} 項設定。要套用到已核算的月份，"
                       "請到該期間按「重新核算」與「重新試算薪資清冊」。")
    elif not problems:
        flash(request, "沒有變更")
    return RedirectResponse("/settings/policy", 303)


@router.get("/settings/holidays")
def holidays_page(request: Request, year: int | None = None,
                  db: Session = Depends(get_session)):
    year = year or dt.date.today().year
    rows = db.scalars(select(Holiday)
                      .where(Holiday.date >= dt.date(year, 1, 1),
                             Holiday.date <= dt.date(year, 12, 31))
                      .order_by(Holiday.date)).all()
    return tpl(request).TemplateResponse("settings_holidays.html", ctx(
        request, db, rows=rows, year=year,
        types=["國定假日", "休息日", "例假日", "颱風假", "店休", "平日"]))


@router.post("/settings/holidays")
async def holidays_save(request: Request, db: Session = Depends(get_session)):
    form = await request.form()
    raw_year = (form.get("year") or "").strip()
    year = int(raw_year) if raw_year.isdigit() else dt.date.today().year
    raw = (form.get("bulk") or "").strip()
    added = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.replace("\t", ",").split(",")]
        try:
            d = dt.date.fromisoformat(parts[0])
        except ValueError:
            continue
        day_type = parts[1] if len(parts) > 1 else "國定假日"
        name = parts[2] if len(parts) > 2 else None
        existing = db.scalars(select(Holiday).where(Holiday.date == d)).first()
        if existing:
            existing.day_type, existing.name = day_type, name
        else:
            db.add(Holiday(date=d, day_type=day_type, name=name))
        added += 1
    db.flush()
    flash(request, f"已設定 {added} 個日期" if added else "沒有可辨識的日期",
          "ok" if added else "err")
    return RedirectResponse(f"/settings/holidays?year={year}", 303)


@router.post("/settings/holidays/{holiday_id}/delete")
def holiday_delete(holiday_id: int, request: Request,
                   db: Session = Depends(get_session)):
    h = db.get(Holiday, holiday_id)
    year = h.date.year if h else dt.date.today().year
    if h:
        db.delete(h)
        db.flush()
        flash(request, "已刪除")
    return RedirectResponse(f"/settings/holidays?year={year}", 303)


# ═══════════════════════════════════════════════════════════════════
#  備份
# ═══════════════════════════════════════════════════════════════════

@router.get("/settings/backup")
def backup_page(request: Request, db: Session = Depends(get_session)):
    from ..db import DATA_DIR
    folder = DATA_DIR / "backups"
    files = sorted(folder.glob("erp-*.db"), reverse=True) if folder.exists() else []
    return tpl(request).TemplateResponse("settings_backup.html", ctx(
        request, db, files=[(f.name, f.stat().st_size,
                             dt.datetime.fromtimestamp(f.stat().st_mtime))
                            for f in files[:30]], folder=folder))


@router.post("/settings/backup")
def backup_run(request: Request, db: Session = Depends(get_session)):
    path = backup()
    flash(request, f"已備份到 {path.name}")
    return RedirectResponse("/settings/backup", 303)
