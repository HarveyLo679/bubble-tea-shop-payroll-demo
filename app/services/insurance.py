# -*- coding: utf-8 -*-
"""勞保 / 職保 / 健保 / 勞退 計算。

這裡是整個系統唯一算保費的地方。原本 Excel 散在四張工作表、
用 VLOOKUP 綁死列號的邏輯，全部集中在這幾個函式。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Bracket, Employee, RateSet

# 保費一律以 30 天為一個月分母（勞保局實務）
MONTH_DAYS = 30

# 《身心障礙者參加社會保險保險費補助辦法》§5：輕度補助自付保費 1/4
#（中度 1/2、重度與極重度全額。本店只做輕度，其餘不會遇到。）
#
# 補助的是「被保險人自付」那一份，**公司負擔完全不變**。適用勞保普通事故、
# 就業保險、健保；不適用職災保險（本來就全額公司負擔、沒有自付額）、
# 勞退（不是社會保險）、二代健保補充保費（健保署明文排除）。
#
# 實務上由戶籍地縣市政府主動報送，勞保局／健保署直接在投保單位的繳款單裡
# 扣掉，公司不必申請。公司收到的帳單既然已經扣過，代扣員工薪水時就必須
# 跟著少扣，否則等於向員工超收。實際補助金額以繳款單為準。
MILD_DISABILITY_SUBSIDY = Decimal("0.25")


def r0(value) -> Decimal:
    """四捨五入到整數元 — 對應 Excel 的 ROUND(x, 0)。

    Python 內建 round() 是銀行家捨入（round-half-even），2.5 會變 2，
    和 Excel/勞保局的算法不一樣，所以一律走 ROUND_HALF_UP。
    """
    return Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


# ═══════════════════════════════════════════════════════════════════
#  級距查表
# ═══════════════════════════════════════════════════════════════════

def lookup_bracket(session: Session, rate_set_id: int, kind: str,
                   salary) -> Optional[Bracket]:
    """等同 VLOOKUP(salary, 級距表, 2, TRUE)：取 min_salary <= salary 的最後一筆。

    薪資低於最低級距時回傳第一級（勞保局實務：不得低於基本工資對應級距）。
    """
    salary = int(Decimal(salary or 0))
    stmt = (select(Bracket)
            .where(Bracket.rate_set_id == rate_set_id, Bracket.kind == kind,
                   Bracket.min_salary <= salary)
            .order_by(Bracket.min_salary.desc()).limit(1))
    hit = session.scalars(stmt).first()
    if hit:
        return hit
    stmt = (select(Bracket)
            .where(Bracket.rate_set_id == rate_set_id, Bracket.kind == kind)
            .order_by(Bracket.min_salary.asc()).limit(1))
    return session.scalars(stmt).first()


def minimum_bracket(session: Session, rate_set_id: int, kind: str) -> Optional[Bracket]:
    """該險種的最低級距。

    四張表的最低級距各不相同：
      勞保 11,100（部分工時）／職保 29,500／健保 29,500／勞退 1,500
    所以「一律以最低級距投保」必須各表分別查，不能共用一個數字。
    """
    stmt = (select(Bracket)
            .where(Bracket.rate_set_id == rate_set_id, Bracket.kind == kind)
            .order_by(Bracket.amount.asc()).limit(1))
    return session.scalars(stmt).first()


def bracket_amount(session: Session, rate_set_id: int, kind: str, salary,
                   override: int | None = None,
                   use_minimum: bool = False) -> int:
    """查投保金額。優先序：手動指定 > 一律最低級距 > 依約定薪資查表。"""
    if override:
        return int(override)
    if use_minimum:
        b = minimum_bracket(session, rate_set_id, kind)
        return int(b.amount) if b else 0
    b = lookup_bracket(session, rate_set_id, kind, salary)
    return int(b.amount) if b else 0


# ═══════════════════════════════════════════════════════════════════
#  投保 / 在職天數
# ═══════════════════════════════════════════════════════════════════

def covered_days(year: int, month: int,
                 start: dt.date | None, end: dt.date | None) -> int:
    """計算當月投保（或在職）天數，一律以 30 天制計算。

    規則（與勞保局『按日計費』一致，並修正原 Excel 的一處 off-by-one）：
      起算日 = max(加保日, 當月1日)
      截止日 = min(退保日, 當月第30日)      ← 退保日為「最後在保日」，含當日
      天數   = 截止日 - 起算日 + 1，夾在 0~30

    月底一律視為 30 日，所以 31 日的月份不會多算一天；2 月若沒退保
    仍算 30 天，2 月中退保則算到實際退保日 — 這正是原表註記
    「2月加保一樣算到30日、2/28退保算28天」的行為。
    """
    if start is None:
        return 0
    # 加保日在本月之後、或退保日在本月之前 → 本月不在保
    if start.year * 12 + start.month > year * 12 + month:
        return 0
    if end and (end.year * 12 + end.month) < (year * 12 + month):
        return 0

    # 31 日到職／退保一律視為第 30 日，否則 31 日到職會算出 0 天，
    # 那個人會整個從薪資清冊消失，當天上的班就發不出工資。
    if start.year == year and start.month == month:
        start_day = min(start.day, MONTH_DAYS)
    else:
        start_day = 1
    if end and end.year == year and end.month == month:
        end_day = min(end.day, MONTH_DAYS)
    else:
        end_day = MONTH_DAYS

    return max(0, min(MONTH_DAYS, end_day - start_day + 1))


# ═══════════════════════════════════════════════════════════════════
#  計算結果
# ═══════════════════════════════════════════════════════════════════

@dataclass
class LaborResult:
    insured_salary: int = 0
    occupational_salary: int = 0
    days: int = 0                           # 勞保投保天數
    occupational_days: int = 0              # 職保投保天數（與勞保各自獨立）
    employee_fee: Decimal = Decimal(0)      # 員工自付（勞保＋就保）
    employer_fee: Decimal = Decimal(0)      # 公司負擔（勞保＋就保）
    occupational_fee: Decimal = Decimal(0)  # 公司負擔職災保險
    subsidy: Decimal = Decimal(0)           # 輕度身心障礙補助（已從 employee_fee 扣掉）
    wage_arrears_base: Decimal = Decimal(0) # 工資墊償計算基數
    employment_insured: bool = True
    note: str = ""


@dataclass
class HealthRow:
    """健保明細一列：員工本人一列，每位眷屬各一列。"""
    label: str
    role: str
    insured_salary: int
    employee_fee: Decimal
    employer_fee: Decimal
    billable: bool = True
    note: str = ""


@dataclass
class HealthResult:
    insured_salary: int = 0
    employee_fee: Decimal = Decimal(0)
    employer_fee: Decimal = Decimal(0)
    supplement_base: int = 0          # 二代健保薪資（中途離職或非員工身分為 0）
    subsidy: Decimal = Decimal(0)     # 輕度身心障礙補助（已從 employee_fee 扣掉）
    mid_month_resign: bool = False
    self_pay_waived: bool = False     # 滿 65 歲等免自付額
    rows: list[HealthRow] = field(default_factory=list)


@dataclass
class PensionResult:
    pension_salary: int = 0
    days: int = 0
    employer_fee: Decimal = Decimal(0)   # 公司提繳 6%
    employee_fee: Decimal = Decimal(0)   # 員工自提 0~6%
    self_rate: float = 0.0
    note: str = ""


# ═══════════════════════════════════════════════════════════════════
#  勞保 + 就業保險 + 職災保險
# ═══════════════════════════════════════════════════════════════════

def calc_labor(session: Session, rates: RateSet, emp: Employee,
               year: int, month: int) -> LaborResult:
    """勞工保險費。

    員工自付 = 投保薪資 × 普通事故費率 × 20% × 天數/30
             + 投保薪資 × 就保費率     × 20% × 天數/30   （適用就保者才加）
    公司負擔 = 同上，比例改 70%
    職保     = 職保投保薪資 × 職災費率 × 天數/30，全額由公司負擔
    每一段各自四捨五入後再相加，與原 Excel 一致。

    雇主、合夥人、已領老年給付再受僱、滿 65 歲者不適用就業保險，
    由 employee.employment_insured 控制。

    勾選「輕度身心障礙」的人，員工自付（勞保＋就保）再打 75 折 —— 那 1/4
    由縣市政府補助。公司負擔與職保完全不受影響。
    """
    res = LaborResult()
    agreed = emp.agreed_salary_at(year, month)
    notes: list[str] = []

    emp_share = Decimal(str(rates.labor_employee_share))
    er_share = Decimal(str(rates.labor_employer_share))

    # ── 勞保 + 就業保險 ──────────────────────────────────────────
    if not emp.labor_insured or not emp.insured_on:
        notes.append("未在本公司投保勞保")
    else:
        res.days = covered_days(year, month, emp.insured_on, emp.uninsured_on)
        res.employment_insured = emp.employment_insured
        if res.days:
            # 投保薪資只在「當月真的有在保」時才填。
            # 天數 0 還顯示 33,300 會讓人以為有投保卻沒繳費（健保也是同樣做法）。
            res.insured_salary = bracket_amount(session, rates.id, "labor", agreed,
                                                emp.labor_salary_override,
                                                emp.use_minimum_bracket)
            ratio = Decimal(res.days) / MONTH_DAYS
            base = Decimal(res.insured_salary)
            ordinary = Decimal(str(rates.labor_ordinary_rate))

            # 普通事故與就業保險是**兩個分項**，勞保局規定「各分項保險費均計至
            # 元，角以下四捨五入」，所以各自進位後再相加，不能合起來算一次。
            # 身心障礙補助同理 —— 補助是掛在各分項底下的，也要分開算：
            #   合起來算：r0(18 × 25%) = r0(4.5) = 5 → 自付 13   ✗
            #   分項算：  r0(17 × 25%) = 4、r0(1 × 25%) = 0 → 自付 14   ✓ 與繳款單相符
            def _fee(rate: Decimal, share: Decimal) -> tuple[Decimal, Decimal]:
                """回傳（扣除補助後的自付額, 補助額）。"""
                fee = r0(base * rate * share * ratio)
                if share == emp_share and emp.mild_disability and fee:
                    sub = r0(fee * MILD_DISABILITY_SUBSIDY)
                    return fee - sub, sub
                return fee, Decimal(0)

            fee, sub = _fee(ordinary, emp_share)
            res.employee_fee, res.subsidy = fee, sub
            res.employer_fee = r0(base * ordinary * er_share * ratio)
            if emp.employment_insured:
                ei = Decimal(str(rates.employment_rate))
                fee, sub = _fee(ei, emp_share)
                res.employee_fee += fee
                res.subsidy += sub
                res.employer_fee += r0(base * ei * er_share * ratio)
            else:
                notes.append("不適用就業保險")

            if res.subsidy:
                notes.append(f"輕度身心障礙，自付減免 {res.subsidy} 元")

            # 工資墊償基金以勞保投保薪資為基數，全公司加總後再乘費率。
            #
            # 只有**一般人員**要提繳 —— 勞基法 §28 是「雇主應按其**常僱勞工**
            # 投保薪資總額…繳納積欠工資墊償基金」，勾了「每分鐘計薪」的
            # 特殊人員（雇主、合夥人、家屬幫忙）不是勞工，不提繳。
            #
            # 判斷**只看這個旗標**。刻意不看健保身分 —— 工資墊償是掛在勞保
            # 底下的，基數也是勞保投保薪資，扯進健保會讓兩張保單互相牽動
            #（改一個人的健保身分，他的工資墊償就莫名其妙變了）。
            # 也不看「不適用就業保險」：那涵蓋滿 65 歲、已領老年給付再受僱的人，
            # 他們仍然是勞工，照樣要提繳。
            #
            # 代價是雇主、合夥人**一定要記得勾**，沒勾就會被算進去。
            if emp.per_minute_pay:
                notes.append("特殊人員，不提繳工資墊償")
            else:
                res.wage_arrears_base = r0(base * ratio)
                # 看起來像雇主／合夥人卻沒勾的，出個提醒讓主管自己確認。
                # 這**只是提示**，不參與計算 —— 真正的判斷還是那個勾選。
                if (emp.health_role == "A.雇主"
                        or "雇主" in (emp.special_status or "")
                        or "合夥" in (emp.special_status or "")):
                    notes.append("看起來是雇主／合夥人卻沒勾「每分鐘計薪」，"
                                 "目前仍提繳工資墊償，請確認")

    # ── 職業災害保險（獨立於勞保）────────────────────────────────
    # 職保自 111/5/1 起是獨立的保險，沒有年齡上限：滿 65 歲已領老年給付、
    # 依法不能再保勞保的人，職保仍然強制納保，全額由公司負擔。
    # 所以這一段不能掛在「有沒有勞保」底下，日期也要自己算。
    if emp.occupational_insured:
        start, end = occupational_dates(emp)
        res.occupational_days = covered_days(year, month, start, end)
        if res.occupational_days:
            # 職保有自己的手動指定欄位：它的最低級距是 29,500，
            # 和勞保部分工時的 11,100 不同，共用一個欄位會算錯。
            res.occupational_salary = bracket_amount(
                session, rates.id, "occupational", agreed,
                emp.occupational_salary_override, emp.use_minimum_bracket)
            res.occupational_fee = r0(
                Decimal(res.occupational_salary)
                * Decimal(str(rates.occupational_rate))
                * Decimal(res.occupational_days) / MONTH_DAYS)
            if not emp.labor_insured:
                notes.append("僅投保職保")
        elif start is None:
            notes.append("已勾選投保職保，但查不到起保日（請填職保加保日或到職日）")
        elif covered_days(year, month, emp.hired_on, emp.resigned_on) > 0:
            # 人還在職卻算不出職保天數，幾乎都是被勞保退保日擋掉的
            notes.append("已勾選投保職保但本月職保天數為 0；若是滿 65 歲退勞保、"
                         "人仍在職，請取消勾選「在本公司投保勞保」或填職保加保日")

    res.note = "；".join(notes)
    return res


def occupational_dates(emp: Employee) -> tuple[dt.date | None, dt.date | None]:
    """職保的起訖日。

    起保日：職保加保日 → 勞保加保日 → 到職日

    退保日看「在本公司投保勞保」有沒有勾：
      · 有勾   → 職保退保日 → 勞保退保日 → 離職日
        （這個人的保險是一起辦的，勞保退掉通常就是整個退掉）
      · 沒勾   → 職保退保日 → 離職日
        （這個人本來就不在勞保裡 —— 例如滿 65 歲已領老年給付 ——
          職保要一路算到離職為止，不能被勞保的日期影響）

    所以 65 歲退勞保、人還在上班的情況，請取消勾選「在本公司投保勞保」，
    或直接填職保加保日／退保日。
    """
    start = emp.occupational_insured_on or emp.insured_on or emp.hired_on
    if emp.labor_insured:
        end = (emp.occupational_uninsured_on or emp.uninsured_on
               or emp.resigned_on)
    else:
        end = emp.occupational_uninsured_on or emp.resigned_on
    return start, end


# ═══════════════════════════════════════════════════════════════════
#  健保
# ═══════════════════════════════════════════════════════════════════

def calc_health(session: Session, rates: RateSet, emp: Employee,
                year: int, month: int) -> HealthResult:
    """全民健康保險費。

    健保以「月」為單位，當月中途轉出者當月不收費（原表的『中途離職(V)』）。

    自付：
      A.雇主  投保金額 × 5.17% × 100%          （投保單位負責人自付全額）
      B.員工  投保金額 × 5.17% × 30% × (1 + 計費眷屬數)
      C.眷屬  投保金額 × 5.17% × 30%           （每位眷屬一列）
    公司：
      投保金額 × 5.17% × 60% × 平均眷屬人數 1.56，眷屬列不再計算。

    眷屬第 4 位（含）以上免收保險費 → health_max_billed_dependants。

    勾選「輕度身心障礙」的人，本人自付額再打 75 折（政府補助 1/4）；
    公司負擔、眷屬那幾列、二代健保補充保費都不受影響。
    """
    res = HealthResult()
    if emp.health_role == "不投保" or not emp.health_insured_on:
        return res

    rate = Decimal(str(rates.health_rate))
    emp_share = Decimal(str(rates.health_employee_share))
    er_share = Decimal(str(rates.health_employer_share))
    avg_dep = Decimal(str(rates.health_avg_dependants))

    # 先確認這個月到底有沒有在保，再決定要不要填投保金額 ——
    # 提早填會讓清冊上出現「還沒加保的人有投保金額」，看起來像漏繳。
    last_day = _month_last_day(year, month)
    end = emp.health_uninsured_on
    if end and (end.year * 12 + end.month) < (year * 12 + month):
        return res  # 之前月份就已退保
    if emp.health_insured_on.year * 12 + emp.health_insured_on.month > year * 12 + month:
        return res  # 還沒加保

    res.insured_salary = bracket_amount(session, rates.id, "health",
                                        emp.agreed_salary_at(year, month),
                                        emp.health_salary_override,
                                        emp.use_minimum_bracket)

    # 中途離職判定：退保日落在當月最後一天之前
    if end and end.year == year and end.month == month and end < last_day:
        res.mid_month_resign = True

    if res.mid_month_resign:
        res.rows.append(HealthRow("本人", emp.health_role, res.insured_salary,
                                  Decimal(0), Decimal(0), False, "當月中途轉出，免收"))
        return res

    base = Decimal(res.insured_salary)

    if emp.health_role == "A.雇主":
        # 投保單位負責人自付全額，公司不另外負擔他的健保費
        self_fee = r0(base * rate)
        employer_fee = Decimal(0)
        owner_note = "雇主自付全額，公司不負擔"
    else:
        self_fee = r0(base * rate * emp_share)
        employer_fee = r0(base * rate * er_share * avg_dep)
        owner_note = ""

    # 滿 65 歲由地方政府補助者免自付額（本人與眷屬都免），公司負擔不受影響
    if emp.health_no_self_pay:
        self_fee = Decimal(0)
        res.self_pay_waived = True
        owner_note = (emp.health_no_self_pay_reason or "免自付額").strip()

    # 輕度身心障礙：政府補助自付保費 1/4，公司負擔不變。
    # 補助是看「那個人本人」的身障身分，所以只減本人這一列，眷屬不減
    #（眷屬如果自己領有手冊，補助會直接掛在他自己的那一列，本系統沒有記錄）。
    if emp.mild_disability and self_fee:
        res.subsidy = r0(self_fee * MILD_DISABILITY_SUBSIDY)
        self_fee -= res.subsidy
        owner_note = "；".join(x for x in (owner_note,
                                          f"輕度身心障礙補助 {res.subsidy} 元") if x)

    res.rows.append(HealthRow("本人", emp.health_role, res.insured_salary,
                              self_fee, employer_fee, True, owner_note))
    res.employee_fee += self_fee
    res.employer_fee += employer_fee

    # 眷屬
    deps = [d for d in emp.dependants if d.is_active_now(last_day)]
    cap = rates.health_max_billed_dependants
    for idx, dep in enumerate(deps, start=1):
        billable = idx <= cap and not emp.health_no_self_pay
        fee = r0(base * rate * emp_share) if billable else Decimal(0)
        label = f"眷屬：{dep.name}" + (f"（{dep.relation}）" if dep.relation else "")
        if emp.health_no_self_pay:
            reason = emp.health_no_self_pay_reason or "免自付額"
        elif idx > cap:
            reason = f"第{idx}位眷屬，免收保險費"
        else:
            reason = ""
        res.rows.append(HealthRow(label, "C.眷屬",
                                  res.insured_salary, fee, Decimal(0), billable, reason))
        res.employee_fee += fee

    # 二代健保薪資：只有本人為「員工」身分且當月未中途離職才計入
    if emp.health_role == "B.員工":
        res.supplement_base = res.insured_salary
    return res


def _month_last_day(year: int, month: int) -> dt.date:
    if month == 12:
        return dt.date(year, 12, 31)
    return dt.date(year, month + 1, 1) - dt.timedelta(days=1)


# ═══════════════════════════════════════════════════════════════════
#  勞退
# ═══════════════════════════════════════════════════════════════════

def calc_pension(session: Session, rates: RateSet, emp: Employee,
                 year: int, month: int, labor_days: int | None = None) -> PensionResult:
    """勞工退休金。

    公司提繳 = 月提繳工資 / 30 × 提繳天數 × 6%
    員工自提 = 月提繳工資 / 30 × 提繳天數 × 自提率(0~6%)

    勞退與勞保各自獨立：沒有勞保的人（例如雇主本人、或未在本公司投保勞保者）
    仍然可以自提勞退，所以提繳起訖日優先用勞退自己的欄位，
    沒填才退回沿用勞保的加退保日。

    雇主（投保單位負責人）不得由公司提繳，只能自提 → pension_enrolled = False。
    自提率取自員工設定，而不是像原 Excel 一律寫死 6%。
    """
    res = PensionResult()
    res.self_rate = emp.pension_self_rate or 0.0

    start = emp.pension_insured_on or emp.insured_on
    end = emp.pension_uninsured_on or emp.uninsured_on
    if start is None:
        res.note = "尚未填寫勞退提繳起始日"
        return res

    if emp.pension_salary_override:
        res.pension_salary = int(emp.pension_salary_override)
    elif emp.use_minimum_bracket:
        # 勞退跟著「向勞保局申報的那個級距」走，而不是勞退表的第一級。
        # 部分工時申報 11,100，勞退就是 11,100 的 6%（＝666）。
        # 勞退表第一級 1,500 是給月提繳工資真的只有 1,500 元的人用的，
        # 拿來當「最低級距」會讓公司每月只提繳 90 元。
        declared = bracket_amount(session, rates.id, "labor",
                                  emp.agreed_salary_at(year, month),
                                  emp.labor_salary_override, use_minimum=True)
        res.pension_salary = bracket_amount(session, rates.id, "pension", declared)
    else:
        res.pension_salary = bracket_amount(session, rates.id, "pension",
                                            emp.agreed_salary_at(year, month))
    # 只有在完全沿用勞保日期時，才能直接借用勞保已經算好的天數
    same_dates = (emp.pension_insured_on is None and emp.pension_uninsured_on is None)
    if labor_days is not None and same_dates and emp.labor_insured:
        res.days = labor_days
    else:
        res.days = covered_days(year, month, start, end)

    if res.days == 0 or res.pension_salary == 0:
        return res

    unit = Decimal(res.pension_salary) / MONTH_DAYS * res.days

    if emp.pension_enrolled:
        res.employer_fee = r0(unit * Decimal(str(rates.pension_employer_rate)))
    else:
        res.note = "雇主本人，公司不得提繳"

    if res.self_rate:
        res.employee_fee = r0(unit * Decimal(str(res.self_rate)))
    return res


# ═══════════════════════════════════════════════════════════════════
#  工資墊償
# ═══════════════════════════════════════════════════════════════════

def wage_arrears_total(rates: RateSet, bases: Iterable[Decimal]) -> Decimal:
    """積欠工資墊償基金 = 全體勞保投保薪資基數合計 × 0.025%（公司負擔）。

    **先加總、再乘費率、只四捨五入一次** —— 不是逐人算再加總。

    依《積欠工資墊償基金提繳及墊償管理辦法》§3：「本基金由雇主依勞工保險
    **投保薪資總額**萬分之二．五按月提繳」，計算基礎是整個投保單位的總額。
    同辦法 §4 還規定是**勞保局**每月計算並繕具提繳單寄給雇主，所以這個數字
    以提繳單為準，公司這邊只是預估。

    兩種算法只差在哪一步進位，但差距會隨人數累積（10 人差 1 元）：
        (A) 先加總再乘   221,200 × 0.025% = 55.30 → 55   ← 就是這個
        (B) 逐人乘再加總 7+9+8+3+…                  → 56
    2026-08-21 與主管確認採 (A)。不要「順手」改成逐人計算。
    """
    total = sum((Decimal(b or 0) for b in bases), Decimal(0))
    return r0(total * Decimal(str(rates.wage_arrears_rate)))
