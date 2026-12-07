# -*- coding: utf-8 -*-
"""從來源 Excel 活頁簿抽出參考資料 → seed/data/*.json

用法：python seed/extract.py <來源活頁簿.xlsx>
活頁簿需包含勞保／職保／健保／勞退級距表、法定假別、獎金級距、薪資基礎、員工名冊等工作表。
"""
import json, re, sys, datetime
from pathlib import Path
import openpyxl

if len(sys.argv) < 2:
    raise SystemExit("用法：python seed/extract.py <來源活頁簿.xlsx>")
SRC = sys.argv[1]
OUT = Path(__file__).parent / "data"
OUT.mkdir(parents=True, exist_ok=True)

wb = openpyxl.load_workbook(SRC, data_only=True)

def num(v):
    """'11,100元' / '11,100' / 11100 → 11100"""
    if v is None: return None
    if isinstance(v, (int, float)): return int(v)
    s = re.sub(r"[^\d]", "", str(v))
    return int(s) if s else None

def d(v):
    if isinstance(v, datetime.datetime): return v.date().isoformat()
    if isinstance(v, datetime.date): return v.isoformat()
    return None

# ---------- 1. 勞保投保薪資分級表 ----------
ws = wb["115年勞保級距表"]
labor = []
for r in range(4, 40):
    grade, lo, hi = ws.cell(r,1).value, ws.cell(r,4).value, ws.cell(r,5).value
    amount = num(ws.cell(r,3).value)
    if amount is None: continue
    labor.append({"grade": str(grade).strip() if grade else "",
                  "min": num(lo) or 0, "max": num(hi), "amount": amount,
                  "part_time": "部份工時" in str(grade or "")})
json.dump(labor, open(OUT/"labor_insurance_brackets.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

# ---------- 2. 職災保險分級表 ----------
ws = wb["115年職保級距表"]
occ = []
for r in range(5, 30):
    amount = num(ws.cell(r,3).value)
    if amount is None: continue
    occ.append({"grade": str(ws.cell(r,1).value or "").strip(),
                "min": num(ws.cell(r,4).value) or 0, "max": num(ws.cell(r,5).value),
                "amount": amount})
json.dump(occ, open(OUT/"occupational_brackets.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

# ---------- 3. 健保投保金額分級表 ----------
ws = wb["115年健保級距表"]
health = []
for r in range(5, 60):
    amount, lo, hi = ws.cell(r,10).value, ws.cell(r,9).value, ws.cell(r,10).value
    lo, amount = num(lo), num(ws.cell(r,10).value)
    if amount is None or amount == 0: continue
    health.append({"min": lo or 0, "amount": amount})
# 左右兩欄合併出完整級數
grades = []
for r in range(5, 60):
    for gcol, acol in ((2,3),(6,7)):
        g, a = ws.cell(r,gcol).value, num(ws.cell(r,acol).value)
        if isinstance(g,(int,float)) and a: grades.append({"grade": int(g), "amount": a})
grades.sort(key=lambda x: x["grade"])
prev = 0
merged = []
for g in grades:
    merged.append({"grade": g["grade"], "min": prev+1 if prev else 0, "amount": g["amount"]})
    prev = g["amount"]
json.dump(merged, open(OUT/"health_brackets.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

# ---------- 4. 勞退月提繳分級表 ----------
ws = wb["115年勞退級距表"]
pension = []
for r in range(4, 70):
    for gcol, acol in ((2,4),(6,8)):
        g, a = ws.cell(r,gcol).value, num(ws.cell(r,acol).value)
        if isinstance(g,(int,float)) and a: pension.append({"grade": int(g), "amount": a})
pension.sort(key=lambda x: x["grade"])
prev = 0
for p in pension:
    p["min"] = prev+1 if prev else 0
    prev = p["amount"]
json.dump(pension, open(OUT/"pension_brackets.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

# ---------- 5. 法定假別 ----------
ws = wb["法定假別"]
leaves = []
for r in range(4, 40):
    short = ws.cell(r,3).value
    if not short: continue
    leaves.append({
        "law": str(ws.cell(r,1).value or "").strip() or None,
        "name": str(ws.cell(r,2).value or "").strip(),
        "code": str(short).strip(),
        "rule": str(ws.cell(r,4).value or "").strip() or None,
        "days_full": ws.cell(r,5).value,
        "days_part": ws.cell(r,6).value,
        "unit_hours": ws.cell(r,7).value,
        "keeps_attendance_bonus": str(ws.cell(r,8).value or "").strip(),   # 有/無
        "pay": str(ws.cell(r,9).value or "").strip(),                      # 全薪/半薪/無薪
        "note1": str(ws.cell(r,10).value or "").strip() or None,
        "note2": str(ws.cell(r,11).value or "").strip() or None,
        "document": str(ws.cell(r,12).value or "").strip() or None,
    })
json.dump(leaves, open(OUT/"leave_types.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

# ---------- 6. 獎金級距 ----------
ws = wb["店長.達標.零差評獎金"]
mgr, target, review = [], [], []
for r in range(9, 22):
    lo, hi = ws.cell(r,1).value, ws.cell(r,3).value
    if not isinstance(lo,(int,float)): continue
    pct, amt, rpct = ws.cell(r,4).value, ws.cell(r,5).value, ws.cell(r,6).value
    if isinstance(pct,(int,float)): mgr.append({"min":int(lo),"max":int(hi),"pct":float(pct)})
    if isinstance(amt,(int,float)): target.append({"min":int(lo),"max":int(hi),"amount":int(amt)})
    if isinstance(rpct,(int,float)): review.append({"min":int(lo),"max":int(hi),"pct":float(rpct)})
json.dump({"manager_pct": mgr, "target_amount": target, "zero_review_pct": review,
           "split": {"fulltime": 0.4, "parttime": 0.6, "manager": 0.0},
           "zero_review_min_revenue": 1000000},
          open(OUT/"bonus_rules.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

# ---------- 7. 薪資基礎 ----------
ws = wb["薪資基礎"]
base = {"pay_grades": [], "allowances": {}, "deductions": []}
for r in range(3, 5):
    base["pay_grades"].append({"level": str(ws.cell(r,2).value or "").strip(),
                               "monthly": num(ws.cell(r,3).value), "hourly": num(ws.cell(r,4).value),
                               "note": str(ws.cell(r,5).value or "").strip() or None})
base["allowances"] = {
    "full_attendance": {"monthly": num(ws.cell(5,3).value), "hourly": num(ws.cell(5,4).value)},
    "overtime_allowance": {"monthly": num(ws.cell(6,3).value), "hourly": num(ws.cell(6,4).value),
                           "note": str(ws.cell(6,5).value or "")},
    "festival_gift": {"monthly": num(ws.cell(7,3).value), "note": str(ws.cell(7,5).value or "")},
    "mileage_per_km": 2,
}
base["supervisor_allowance"] = []
for r in range(8, 12):
    title = str(ws.cell(r,2).value or "").strip()
    if not title: continue
    base["supervisor_allowance"].append({"title": title,
        "monthly": num(ws.cell(r,3).value) or 0, "hourly": num(ws.cell(r,4).value) or 0})
for r in range(24, 30):
    name = str(ws.cell(r,1).value or "").strip()
    if not name: continue
    base["deductions"].append({"name": name, "amount": num(ws.cell(r,2).value),
                               "note": " ".join(str(ws.cell(r,c).value) for c in (3,4,5) if ws.cell(r,c).value)})
json.dump(base, open(OUT/"salary_base.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

# ---------- 8. 在職 + 離職員工 ----------
def read_people(sheet, first_row, active):
    ws = wb[sheet]
    out = []
    for r in range(first_row, 200):
        emp_type = ws.cell(r,1).value
        hired = ws.cell(r,2).value
        if not emp_type or not isinstance(hired, (datetime.datetime, datetime.date)): continue
        code = ws.cell(r,6).value
        out.append({
            "employment_type": str(emp_type).strip(),
            "hired_on": d(hired), "insured_on": d(ws.cell(r,3).value),
            "resigned_on": d(ws.cell(r,4).value), "uninsured_on": d(ws.cell(r,5).value),
            "code": str(code).strip() if code is not None else None,
            "name": (str(ws.cell(r,7).value).strip() if ws.cell(r,7).value else None),
            "title": (str(ws.cell(r,8).value).strip() if ws.cell(r,8).value else None),
            "base_monthly": num(ws.cell(r,9).value) or 0,
            "hourly_rate": num(ws.cell(r,10).value) or 0,
            "hours_per_day": ws.cell(r,11).value, "days_per_week": ws.cell(r,12).value,
            "birth_date": d(ws.cell(r,20).value),
            "national_id": (str(ws.cell(r,23).value).strip() if ws.cell(r,23).value else None),
            "gender": (str(ws.cell(r,24).value).strip() if ws.cell(r,24).value else None),
            "education": (str(ws.cell(r,25).value).strip() if ws.cell(r,25).value else None),
            "domicile": (str(ws.cell(r,26).value).strip() if ws.cell(r,26).value else None),
            "address": (str(ws.cell(r,27).value).strip() if ws.cell(r,27).value else None),
            "dependants": ws.cell(r,30).value,
            "bank_account": (str(ws.cell(r,31).value).strip() if ws.cell(r,31).value else None),
            # 原表有兩個互相矛盾的欄位：AF「勞退提撥率」與 AG「勞退自提(V)」。
            # 實際扣款的公式只看 V 旗標且固定用 6%，AF 欄從未被任何公式引用，
            # 所以以 V 旗標為準，AF 的值另外留在備註供人工核對。
            "pension_self_rate_column": ws.cell(r,32).value or 0,
            "pension_self_flag": (str(ws.cell(r,33).value).strip() if ws.cell(r,33).value else None),
            "converted_fulltime_on": d(ws.cell(r,34).value),
            # 備註(35) 在原檔多半是空的，真正的異動歷程寫在 歷史狀態(36) 與其後的溢出欄
            "note": "\n".join(
                str(ws.cell(r,c).value).strip()
                for c in range(35, 41) if ws.cell(r,c).value
            ) or None,
            "active": active,
        })
    return out

people = read_people("基本資料表(勞工名卡)", 4, True) + read_people("離職員工", 4, False)

# ---------- 8b. 勞保／健保／勞退 三張明細表的備註 ----------
# 這些備註裡有「合夥人不適用就保」「65歲以上」「身心障礙」這類主檔沒有、
# 但會影響保費的資訊，一併帶過來避免遺失。
#
# 不能用列號直接對應 —— 健保表為每位眷屬多插了一列，後面全部位移。
# 改成讀該列姓名欄的公式（形如 ='基本資料表(勞工名卡)'!G9），
# 從中解析出它實際指向主檔的哪一列。
wbf = openpyxl.load_workbook(SRC, data_only=False)
REF_RE = re.compile(r"基本資料表\(勞工名卡\)'?!\$?G\$?(\d+)")

DETAIL_NOTES = [
    ("勞保", 6, 16, "勞保"),      # (工作表, 姓名欄, 備註欄, 標籤)
    ("健保", 6, 15, "健保"),
    ("勞退", 7, 13, "勞退"),
]
# 基本資料表列號 → 該員工（主檔資料列從第 4 列開始）
by_master_row = {4 + i: p for i, p in enumerate(people) if p["active"]}

for sheet, name_col, note_col, label in DETAIL_NOTES:
    ws, wsf = wb[sheet], wbf[sheet]
    for r in range(1, 60):
        note = ws.cell(r, note_col).value
        formula = wsf.cell(r, name_col).value
        if not note or not isinstance(formula, str):
            continue
        m = REF_RE.search(formula)
        if not m:
            continue
        person = by_master_row.get(int(m.group(1)))
        if person is None:
            continue
        person.setdefault("detail_notes", {})[label] = str(note).strip()

json.dump(people, open(OUT/"employees.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

for f in sorted(OUT.glob("*.json")):
    rows = json.loads(f.read_text(encoding="utf-8"))
    print(f"{f.name:38s} {len(rows):>4} 筆")
