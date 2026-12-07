# -*- coding: utf-8 -*-
"""把 seed/data/*.json 載入資料庫。可重複執行（已存在的不會重複建立）。

    python -m app.seed              # 建立級距表、費率、假別、獎金規則、薪資基礎
    python -m app.seed --employees  # 連同員工名冊一起匯入
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from decimal import Decimal

from sqlalchemy import func, select

from .db import BASE_DIR, SessionLocal, init_db
from .models import (BonusRule, BonusSetting, Bracket, Company, Dependant,
                     Employee, LeaveType, RateSet, SalaryBase, SalaryChange)
from .services import policy as policy_svc

DATA = BASE_DIR / "seed" / "data"
DEFAULT_YEAR = 115          # 民國年
GREGORIAN = DEFAULT_YEAR + 1911


def load(name: str):
    path = DATA / f"{name}.json"
    if not path.exists():
        raise SystemExit(f"找不到 {path}，請先執行：python seed/extract.py <來源活頁簿.xlsx>")
    return json.loads(path.read_text(encoding="utf-8"))


def _date(s):
    if not s:
        return None
    try:
        return dt.date.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def seed_company(db):
    if db.scalar(select(func.count()).select_from(Company)):
        return
    db.add(Company(name="示範商行", store_name="示範茶飲#示範一號店"))


def seed_rates_and_brackets(db, year: int = DEFAULT_YEAR):
    rs = db.scalars(select(RateSet).where(RateSet.year == year)).first()
    if rs is None:
        rs = RateSet(year=year, effective_from=dt.date(year + 1911, 1, 1),
                     note="由原始 Excel『115年各級距表』匯入")
        db.add(rs)
        db.flush()

    if db.scalar(select(func.count()).select_from(Bracket)
                 .where(Bracket.rate_set_id == rs.id)):
        return rs

    for row in load("labor_insurance_brackets"):
        db.add(Bracket(rate_set_id=rs.id, kind="labor", grade=row["grade"],
                       min_salary=row["min"], max_salary=row.get("max"),
                       amount=row["amount"], part_time=row.get("part_time", False)))
    for row in load("occupational_brackets"):
        db.add(Bracket(rate_set_id=rs.id, kind="occupational", grade=row["grade"],
                       min_salary=row["min"], max_salary=row.get("max"),
                       amount=row["amount"]))
    for row in load("health_brackets"):
        db.add(Bracket(rate_set_id=rs.id, kind="health",
                       grade=f"第{row['grade']}級", min_salary=row["min"],
                       amount=row["amount"]))
    for row in load("pension_brackets"):
        db.add(Bracket(rate_set_id=rs.id, kind="pension",
                       grade=f"第{row['grade']}級", min_salary=row["min"],
                       amount=row["amount"]))
    db.flush()
    return rs


def seed_leave_types(db):
    if db.scalar(select(func.count()).select_from(LeaveType)):
        return
    pay_map = {"全薪": 1.0, "半薪": 0.5, "無薪": 0.0}
    for row in load("leave_types"):
        pay_label = (row.get("pay") or "").strip()
        db.add(LeaveType(
            code=row["code"], name=row["name"], law=row.get("law"),
            rule=row.get("rule"),
            days_full=row["days_full"] if isinstance(row.get("days_full"), (int, float)) else None,
            days_part=str(row["days_part"]) if row.get("days_part") else None,
            unit_hours=row["unit_hours"] if isinstance(row.get("unit_hours"), (int, float)) else None,
            keeps_attendance_bonus=(row.get("keeps_attendance_bonus") == "有"),
            pay_ratio=pay_map.get(pay_label, 1.0), pay_label=pay_label or None,
            document=row.get("document"),
            note="\n".join(x for x in (row.get("note1"), row.get("note2")) if x) or None))
    db.flush()


def seed_bonus_revisions(db, rules=None) -> int:
    """把「規則改版」的級距補進去。已經有同一版就跳過。

    seed_bonus 只在資料庫還沒有任何級距時才跑，所以主管那台**既有的**
    資料庫不會拿到新版級距 —— 改版必須另外補一次，而且要可以重複執行。
    """
    rules = rules or load("bonus_rules")
    added = 0
    for key, val, note in rules.get("new_settings", []):
        if db.scalars(select(BonusSetting)
                      .where(BonusSetting.key == key)).first() is None:
            db.add(BonusSetting(key=key, value=val, note=note))
            added += 1
    for rev in rules.get("revisions", []):
        kind, ym = rev["kind"], int(rev["effective_ym"])
        if db.scalar(select(func.count()).select_from(BonusRule)
                     .where(BonusRule.kind == kind,
                            BonusRule.effective_ym == ym)):
            continue
        for r in rev["rules"]:
            db.add(BonusRule(kind=kind, effective_ym=ym,
                             min_revenue=r["min"], max_revenue=r["max"],
                             pct=r.get("pct"), amount=r.get("amount")))
            added += 1
    if added:
        db.flush()
    return added


def seed_bonus(db):
    rules = load("bonus_rules")
    # 先補第一版（effective_ym=0），再補改版的 —— 順序反過來的話，改版那幾筆
    # 會讓下面的「已經有級距了」判斷成立，第一版就永遠不會進去。
    if db.scalar(select(func.count()).select_from(BonusRule)):
        seed_bonus_revisions(db, rules)
        return
    for r in rules["manager_pct"]:
        db.add(BonusRule(kind="manager", min_revenue=r["min"],
                         max_revenue=r["max"], pct=r["pct"]))
    for r in rules["target_amount"]:
        db.add(BonusRule(kind="target", min_revenue=r["min"],
                         max_revenue=r["max"], amount=r["amount"]))
    for r in rules["zero_review_pct"]:
        db.add(BonusRule(kind="zero_review", min_revenue=r["min"],
                         max_revenue=r["max"], pct=r["pct"]))
    seed_bonus_revisions(db, rules)
    for key, val, note in [
        ("zero_review_fulltime", rules["split"]["fulltime"], "正職分配比例，均分"),
        ("zero_review_parttime", rules["split"]["parttime"], "計時分配比例，依上班時數"),
        ("zero_review_manager", rules["split"]["manager"], "店長分配比例"),
        ("zero_review_min_revenue", rules["zero_review_min_revenue"],
         "營業額未達此金額不發放"),
    ]:
        db.add(BonusSetting(key=key, value=val, note=note))
    db.flush()


def seed_salary_base(db):
    if db.scalar(select(func.count()).select_from(SalaryBase)):
        return
    sb = load("salary_base")
    for g in sb["pay_grades"]:
        db.add(SalaryBase(category="pay_grade", key=g["level"],
                          monthly=g.get("monthly") or 0, hourly=g.get("hourly") or 0,
                          note=g.get("note")))
    a = sb["allowances"]
    db.add(SalaryBase(category="allowance", key="全勤津貼",
                      monthly=a["full_attendance"]["monthly"] or 0,
                      hourly=a["full_attendance"]["hourly"] or 0))
    db.add(SalaryBase(category="allowance", key="加班津貼",
                      monthly=a["overtime_allowance"]["monthly"] or 0,
                      hourly=a["overtime_allowance"]["hourly"] or 0,
                      note=a["overtime_allowance"].get("note")))
    db.add(SalaryBase(category="allowance", key="三節禮金",
                      monthly=a["festival_gift"]["monthly"] or 0,
                      note=a["festival_gift"].get("note")))
    db.add(SalaryBase(category="allowance", key="里程津貼(每公里)",
                      monthly=0, hourly=a.get("mileage_per_km", 2),
                      note="每公里 2 元"))
    for s in sb["supervisor_allowance"]:
        db.add(SalaryBase(category="supervisor", key=s["title"],
                          monthly=s["monthly"], hourly=s["hourly"]))
    for d in sb["deductions"]:
        if d.get("amount") is None:
            continue
        db.add(SalaryBase(category="deduction", key=d["name"],
                          monthly=d["amount"], note=d.get("note")))
    db.flush()


# ═══════════════════════════════════════════════════════════════════

_SUPERVISOR = {"店長": 3000, "儲備幹部": 0, "雇主": 0}


def seed_employees(db, source: str = "employees"):
    """匯入在職 + 離職員工。姓名在原檔已被清空者，以『員工#編號』暫代。

    employees.json 含身分證字號、住址、薪資帳號，不會放進版本控制，
    所以從 GitHub 取得的副本不會有這個檔案 —— 這是正常的，
    員工資料另外用資料庫備份檔交付。
    """
    if db.scalar(select(func.count()).select_from(Employee)):
        print("  員工資料已存在，略過")
        return

    if not (DATA / f"{source}.json").exists():
        print("  找不到 seed/data/employees.json（含個資，不隨程式碼發布）")
        print("  → 員工資料請用「設定 → 備份資料」產生的 .db 檔交付，")
        print("    或在系統裡逐筆新增。其餘設定已全部載入完成。")
        return

    rows = load(source)
    seen: set[str] = set()
    n = 0
    for i, r in enumerate(rows, start=1):
        code = (r.get("code") or "").strip()
        if not code:
            code = f"L{i:04d}"           # 離職員工原檔無編號
        while code in seen:
            code = f"{code}-2"
        seen.add(code)

        name = (r.get("name") or "").strip() or f"員工#{code}"
        emp_type = r.get("employment_type") or "計時"
        title = r.get("title")
        note = r.get("note")

        detail_notes = r.get("detail_notes") or {}
        if detail_notes:
            note = ((note + "\n") if note else "") + "\n".join(
                f"[{k}明細表備註] {v}" for k, v in detail_notes.items())

        # 明細表若註明「未在本公司投保」，該項保險就不計費
        def _not_insured(kind: str) -> bool:
            return "未在本公司投保" in (detail_notes.get(kind) or "")

        labor_off = _not_insured("勞保")
        health_off = _not_insured("健保")
        pension_off = _not_insured("勞退")

        # 從備註判斷特殊身分。這些身分會影響保費：
        #   雇主／合夥人   → 不適用就業保險、公司不得提繳勞退、健保自付全額
        #   滿 65 歲／退休再就業 → 不適用就業保險
        blob = f"{note or ''} {title or ''}"
        is_owner = ("雇主" in blob) or ("合夥人" in blob)
        no_employment_ins = is_owner or ("65歲" in blob) or ("退休再就業" in blob)
        # 滿 65 歲由地方政府補助保費者免健保自付額
        waive_health = ("免自負額" in blob) or ("65歲" in blob)
        # 計時人員一律以各項保險的最低級距投保（雇主／合夥人除外，他們薪資較高）
        use_min = (emp_type == "計時") and not is_owner

        # 勞退自提：以原表實際扣款依據的 V 旗標為準，固定 6%。
        # AF 欄「勞退提撥率」從未被任何公式引用，若與 V 旗標不一致就留註記。
        has_flag = bool(r.get("pension_self_flag"))
        rate_col = float(r.get("pension_self_rate_column") or 0)
        self_rate = 0.06 if has_flag else 0.0
        if not has_flag and rate_col > 0:
            note = ((note + "\n") if note else "") + (
                f"【待確認】原表「勞退提撥率」欄填 {rate_col:g}，"
                f"但未勾選勞退自提，實際薪資並未扣款；已先設為不自提，請確認。")

        emp = Employee(
            code=code, name=name, employment_type=emp_type, title=title,
            hired_on=_date(r.get("hired_on")), resigned_on=_date(r.get("resigned_on")),
            converted_fulltime_on=_date(r.get("converted_fulltime_on")),
            national_id=r.get("national_id"), birth_date=_date(r.get("birth_date")),
            gender=r.get("gender"), education=r.get("education"),
            domicile=r.get("domicile"), address=r.get("address"),
            bank_account=r.get("bank_account"),
            base_monthly=Decimal(r.get("base_monthly") or 0),
            hourly_rate=Decimal(r.get("hourly_rate") or 0),
            hours_per_day=float(r.get("hours_per_day") or 0),
            days_per_week=float(r.get("days_per_week") or 0),
            insured_on=_date(r.get("insured_on")),
            uninsured_on=_date(r.get("uninsured_on")),
            health_insured_on=_date(r.get("insured_on")),
            health_uninsured_on=_date(r.get("uninsured_on")),
            labor_insured=not labor_off,
            occupational_insured=not labor_off,
            employment_insured=(not no_employment_ins) and not labor_off,
            pension_enrolled=not (is_owner or pension_off),
            pension_self_rate=self_rate,
            health_role=("不投保" if health_off else
                         ("A.雇主" if is_owner else "B.員工")),
            health_no_self_pay=waive_health,
            health_no_self_pay_reason=("滿65歲，地方政府補助" if waive_health else None),
            use_minimum_bracket=use_min,
            special_status=("雇主／合夥人" if is_owner else
                            ("滿65歲／退休再就業" if no_employment_ins else None)),
            note=note, active=bool(r.get("active")),
        )
        # 津貼帶入薪資基礎預設值
        if emp_type == "正職":
            emp.attendance_allowance = Decimal(1500)
            emp.overtime_allowance = Decimal(1500)
        if title in _SUPERVISOR:
            emp.supervisor_allowance = Decimal(_SUPERVISOR[title])

        db.add(emp)
        db.flush()

        # 扶養親屬(包含本人) > 1 → 建立眷屬佔位，讓主管進系統後補資料
        deps = r.get("dependants")
        if isinstance(deps, (int, float)) and deps > 1:
            for k in range(1, int(deps)):
                db.add(Dependant(employee_id=emp.id, name=f"（待補）眷屬{k}",
                                 relation=None, insured_on=emp.health_insured_on,
                                 note="由原 Excel『扶養親屬(包含本人)』欄位推算，請補姓名與身分證字號"))
        if note:
            db.add(SalaryChange(employee_id=emp.id,
                                effective_from=emp.hired_on or dt.date.today(),
                                field="備註轉入", new_value=None,
                                note=note))
        n += 1
    print(f"  匯入員工 {n} 人")


def main(with_employees: bool = False):
    init_db()
    with SessionLocal() as db:
        seed_company(db)
        rs = seed_rates_and_brackets(db)
        seed_leave_types(db)
        seed_bonus(db)
        seed_salary_base(db)
        policy_svc.ensure_defaults(db)
        if with_employees:
            seed_employees(db)
        db.commit()

        print(f"✓ 年度費率：民國 {rs.year} 年")
        for kind, label in [("labor", "勞保"), ("occupational", "職保"),
                            ("health", "健保"), ("pension", "勞退")]:
            c = db.scalar(select(func.count()).select_from(Bracket)
                          .where(Bracket.rate_set_id == rs.id, Bracket.kind == kind))
            print(f"  {label}級距 {c} 級")
        print(f"✓ 假別 {db.scalar(select(func.count()).select_from(LeaveType))} 種")
        print(f"✓ 獎金級距 {db.scalar(select(func.count()).select_from(BonusRule))} 筆")
        print(f"✓ 員工 {db.scalar(select(func.count()).select_from(Employee))} 人")


if __name__ == "__main__":
    main(with_employees="--employees" in sys.argv)
