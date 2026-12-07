# -*- coding: utf-8 -*-
"""出勤：POS 打卡匯入 → 日結 → 加班費核算。

對應原本『出勤.加班核算表』。原表一天可能有 2~3 列打卡，靠人工在第一列
填整天班表、其餘列歸零；這裡改成自動把同一人同一天的所有打卡合併成一筆。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING
from typing import Optional

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import (AttendanceDay, Employee, Holiday, PayPeriod,
                      PunchRecord, WorkShift)

# 加班費倍率（勞基法 §24、§39）
#
# 每個日別分成一或多個「計費群組」，群組內各段先以精確值相加，
# 最後整組才無條件進位到元 —— 這與原 Excel 的 AE/AF/AG/AH/AI 欄一致，
# 若改成每段各自進位，金額會多出 1 元。
#
# 國定假日拆成兩組是因為前 8 小時的加給依所得稅法免稅，須單獨列示。
RATES: dict[str, list[list[tuple[float | None, Decimal]]]] = {
    "平日":   [[(2, Decimal("1.34")), (None, Decimal("1.67"))]],
    "休息日": [[(2, Decimal("1.34")), (6, Decimal("1.67")), (None, Decimal("2.67"))]],
    "例假日": [[(None, Decimal("2"))]],
    # 國定假日出勤：正職月薪已含當日工資 → 再加發 1 倍；計時人員平常無此工資 → 2 倍
    "國定假日_正職": [[(8, Decimal("1"))],
                      [(2, Decimal("1.34")), (None, Decimal("1.67"))]],
    "國定假日_計時": [[(8, Decimal("2"))],
                      [(2, Decimal("1.34")), (None, Decimal("1.67"))]],
}

# 休息：上班 4 小時「之後」有 30 分鐘休息（勞基法 §35）
#
# 注意是「上班 4 小時 → 休息 30 分鐘」，不是「4 小時之內含 30 分鐘休息」。
# 所以在店 8.5 小時、只休息一次的人，是「4 小時＋30 分休息＋4 小時」＝實際工時 8 小時；
# 第二個 4 小時做完就直接下班，等於把第二次休息換成提早回家。
# 在店 10 小時則會有兩次休息（共 1 小時），實際工時 9 小時。
BREAK_AFTER_MINUTES = 4 * 60
BREAK_UNIT_MINUTES = 30
# 打卡空檔超過這個長度就不是休息，而是分段上班（兩頭班）：不計薪，但也不算休息超時
BREAK_SPLIT_MINUTES = 60

STANDARD_DAY_HOURS = 8

# 收店班：班表結束前這段時間內打下班卡，一律算到班表結束時間。
#
# 22:30 收店的人 22:01、22:18、22:28 打卡，都算做到 22:30 —— 收完店
# 各自整理完才刷卡，時間本來就會零散，不該一分一分去扣。
# 只套用在「班表結束時間 ≥ 22:00」的收店班，日班不適用
#（日班提早半小時走是早退，不是收店）。
CLOSE_SHIFT_FROM_HOUR = 22
CLOSE_SHIFT_GRACE_MINUTES = 30


def ceil2(value) -> float:
    """對應 Excel 的 ROUNDUP(x, 2)。"""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_CEILING))


def ceil0(value) -> Decimal:
    """對應 Excel 的 ROUNDUP(x, 0) — 加班費一律無條件進位到元。"""
    return Decimal(value).quantize(Decimal("1"), rounding=ROUND_CEILING)


# ═══════════════════════════════════════════════════════════════════
#  CSV 匯入
# ═══════════════════════════════════════════════════════════════════

@dataclass
class ImportResult:
    total: int = 0
    imported: int = 0
    skipped: int = 0
    unknown_codes: set[str] = field(default_factory=set)
    problems: list[str] = field(default_factory=list)
    dates: set[dt.date] = field(default_factory=set)


_CODE_RE = re.compile(r'="?(\d+)"?')          # POS 匯出格式 ="20240802"
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")


def _clean_code(raw: str) -> str:
    raw = (raw or "").strip()
    m = _CODE_RE.fullmatch(raw)
    if m:
        return m.group(1)
    return raw.strip('="')


def _parse_span(raw: str) -> tuple[Optional[dt.time], Optional[dt.time]]:
    """'08:52 ~ 14:12' → (08:52, 14:12)；'08:52 ~ ' → (08:52, None)。"""
    parts = (raw or "").split("~")
    def one(s):
        m = _TIME_RE.search(s or "")
        if not m:
            return None
        h, mi = int(m.group(1)), int(m.group(2))
        return dt.time(h % 24, mi)
    if len(parts) == 1:
        return one(parts[0]), None
    return one(parts[0]), one(parts[1])


def _parse_date(raw: str) -> Optional[dt.date]:
    raw = (raw or "").strip().strip('="')
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return dt.datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def import_punches(session: Session, period: PayPeriod, content: bytes) -> ImportResult:
    """匯入 POS 匯出的打卡 CSV。同一期間重匯會先清掉舊資料。

    欄位：員工編號 / 員工姓名 / 員工帳號 / 打卡日期 / 上班_下班時間 /
          打卡地點 / 工作時數 / 狀態
    """
    res = ImportResult()

    text = None
    for enc in ("utf-8-sig", "utf-8", "big5", "cp950"):
        try:
            text = content.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("無法辨識檔案編碼，請確認是 UTF-8 或 Big5 的 CSV")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("CSV 沒有標題列")
    headers = {h.strip(): h for h in reader.fieldnames}

    def pick(row, *names):
        for n in names:
            if n in headers:
                return (row.get(headers[n]) or "").strip()
        return ""

    # 先建立 編號 → 員工 對照
    emp_by_code = {e.code: e for e in session.scalars(select(Employee)).all()}
    emp_by_name = {e.name: e for e in session.scalars(select(Employee)).all() if e.name}

    session.execute(delete(PunchRecord).where(PunchRecord.period_id == period.id))

    rows: list[PunchRecord] = []
    for row in reader:
        res.total += 1
        code = _clean_code(pick(row, "員工編號"))
        name = pick(row, "員工姓名")
        work_date = _parse_date(pick(row, "打卡日期"))
        if not work_date:
            res.skipped += 1
            res.problems.append(f"第 {res.total} 列：打卡日期無法解析")
            continue
        if work_date.year != period.year or work_date.month != period.month:
            res.skipped += 1
            continue

        emp = emp_by_code.get(code) or emp_by_name.get(name)
        if emp is None:
            res.unknown_codes.add(f"{code} {name}".strip())

        pin, pout = _parse_span(pick(row, "上班/下班時間", "上班_下班時間", "上班下班時間"))
        problem = None
        if pin and not pout:
            problem = "未打下班卡"
        elif not pin:
            problem = "未打上班卡"

        rows.append(PunchRecord(
            period_id=period.id, employee_id=emp.id if emp else None,
            employee_code=code, employee_name=name or (emp.name if emp else None),
            work_date=work_date, punch_in=pin, punch_out=pout,
            location=pick(row, "打卡地點") or None,
            raw_hours=pick(row, "工作時數") or None,
            status=pick(row, "狀態") or None,
            problem=problem if emp else (problem or "查無此員工"),
        ))
        res.dates.add(work_date)
        res.imported += 1

    session.add_all(rows)
    session.flush()
    return res


# ═══════════════════════════════════════════════════════════════════
#  日別認定
# ═══════════════════════════════════════════════════════════════════

def day_type_for(session: Session, day: dt.date,
                 holidays: dict[dt.date, Holiday] | None = None) -> str:
    """回傳 平日 / 休息日 / 例假日 / 國定假日 / 颱風假 / 店休。

    一律以『假日認定』設定的為準，沒設定的日子都是平日。

    這裡刻意不再用「週六＝休息日、週日＝例假日」推定：店是七天營業，
    人員的例假／休息日跟著各自的七日週期走，不是日曆上的週末。
    照週末推定會把週末班全部算成 1.34~2.67 倍加班，時薪 200 的人
    上三天 24 小時會從 4,800 變成 7,340。
    要對個別日期用休息日／例假日倍率，請到「設定 → 假日認定」指定。
    """
    h = (holidays or {}).get(day)
    if h:
        return h.day_type
    return "平日"


def load_holidays(session: Session, year: int, month: int) -> dict[dt.date, Holiday]:
    start = dt.date(year, month, 1)
    end = dt.date(year + (month == 12), (month % 12) + 1, 1)
    rows = session.scalars(select(Holiday).where(Holiday.date >= start,
                                                 Holiday.date < end)).all()
    return {h.date: h for h in rows}


# ═══════════════════════════════════════════════════════════════════
#  加班費
# ═══════════════════════════════════════════════════════════════════

@dataclass
class OvertimeBreakdown:
    segments: list[dict] = field(default_factory=list)
    total: Decimal = Decimal(0)
    holiday_within_8: Decimal = Decimal(0)   # 國定假日 8 小時內加給 → 免稅


def calc_overtime_pay(day_type: str, ot_hours: float, hourly: Decimal,
                      is_fulltime: bool) -> OvertimeBreakdown:
    """依日別把加班時數切段乘倍率；同一計費群組先精確加總，整組再無條件進位。"""
    out = OvertimeBreakdown()
    if ot_hours <= 0 or hourly <= 0:
        return out

    if day_type == "國定假日":
        key = "國定假日_正職" if is_fulltime else "國定假日_計時"
    else:
        # 颱風假、店休不在 RATES 裡，會落到「平日」——
        # 停班日還是有人進店幫忙，做超過 8 小時一樣是延長工時
        key = day_type if day_type in RATES else "平日"

    remaining = Decimal(str(ot_hours))
    for gi, group in enumerate(RATES[key]):
        exact = Decimal(0)
        used = []
        for cap, mult in group:
            if remaining <= 0:
                break
            hours = remaining if cap is None else min(remaining, Decimal(str(cap)))
            exact += hourly * hours * mult
            used.append((hours, mult))
            remaining -= hours
        if not used:
            continue
        amount = ceil0(exact)
        for hours, mult in used:
            out.segments.append({"hours": float(hours), "multiplier": float(mult)})
        out.segments[-1]["group_amount"] = int(amount)
        out.total += amount
        if key.startswith("國定假日") and gi == 0:
            out.holiday_within_8 = amount
    return out


def minutes_between(start: dt.time, end: dt.time) -> int:
    """跨午夜自動 +24 小時。"""
    s = start.hour * 60 + start.minute
    e = end.hour * 60 + end.minute
    if e < s:
        e += 24 * 60
    return e - s


def auto_break_minutes(in_store_minutes: int,
                       after: int = BREAK_AFTER_MINUTES,
                       unit: int = BREAK_UNIT_MINUTES) -> int:
    """在店時間 → 應扣的休息分鐘。每工作滿 4 小時給 30 分鐘休息。

    休息一律以 **30 分鐘整** 計，不管實際休息 20 分還是 26 分 ——
    休息卡的目的是確保人員有足夠休息，不是把幾分鐘的差距算進薪水。
    所以有打休息卡和沒打休息卡的人，扣的分鐘數完全一樣，不會有差距。

      在店 ≦ 4 小時      → 0
      在店 4 ~ 8.5 小時  → 30
      在店 8.5 ~ 13 小時 → 60
    """
    brk = 0
    limit = after                       # 240 → 510 → 780 …
    while in_store_minutes > limit:
        brk += unit
        limit += unit + after
    return brk


# 每分鐘計薪人員（老闆、主管這類不打休息卡的）的自動休息扣除。
# 一般人員是「在店超過 4 小時就扣 30 分」；這裡是「在店滿 4.5 小時才扣 30 分」，
# 也就是要真的待到該休息了才扣 —— 每分鐘計薪的人本來就精確到分鐘，
# 不該因為多待了 10 分鐘就被扣掉半小時。
PER_MINUTE_BREAK_AFTER = 270      # 在店滿 4.5 小時才扣休息
PER_MINUTE_BREAK_MAX = 30         # 一天最多扣 30 分鐘，待再久也不會扣到 60


def per_minute_break_minutes(in_store_minutes: int) -> int:
    """每分鐘計薪人員：在店滿 4.5 小時扣 30 分鐘，**一天最多就是 30 分**。

    和一般人員不同 —— 一般人員在店滿 8.5 小時會扣到第二次（共 60 分），
    這裡不會：這些人（老闆、主管）是隨時在顧店，不會真的離開兩次。
    """
    return PER_MINUTE_BREAK_MAX if in_store_minutes >= PER_MINUTE_BREAK_AFTER else 0


# 幾點之後開始上班就不扣休息（一般人員適用，每分鐘計薪的人不受影響）。
#
# 下午到晚上的時段沒有尖峰，人員在店裡隨時都能喘口氣，不會有固定的
# 休息時段把人換下來，所以整段都算工作時間，不另外扣休息。
NO_BREAK_START_HOUR = 15


def punched_break_minutes(gaps: list[int], unit: int = BREAK_UNIT_MINUTES,
                          split: int = BREAK_SPLIT_MINUTES) -> int:
    """**有打休息卡**時，依實際空檔換算不計薪的休息分鐘。

    一次休息**最多只算 30 分鐘**：30 分以內無條件算成 30 分，超過 30 分的
    部分是「休息超時」（見 break_overrun），不會再多扣一段。全部加總之後
    再無條件進位到 30 分鐘的整數倍：

        打卡休息 20 分  → 扣 30
        打卡休息 30 分  → 扣 30
        打卡休息 31 分  → 扣 30，另記 1 分超時
        打卡休息 45 分  → 扣 30，另記 15 分超時
        打卡休息 20＋25 → 合計 45 → 扣 60
        打卡休息 45＋40 → 各算 30 → 合計 60 → 扣 60，另記 25 分超時

    以前是連超過的部分也當成休息一起進位，31 分鐘的休息會被扣 60 分 ——
    同樣在店 7.5 小時，沒打休息卡的人只扣 30 分，打了卡的人反而吃虧，
    和「有沒有打休息卡扣的分鐘數都一樣」正好相反。超時該記的照樣記，
    只是不再多扣一次薪水。

    超過 60 分鐘的空檔是分段上班（兩頭班），不算休息，在這裡先排除。
    """
    total = sum(min(g, unit) for g in gaps if 0 < g <= split)
    if total <= 0:
        return 0
    return -(-total // unit) * unit          # 無條件進位到 unit 的倍數


def break_overrun(gaps: list[int], unit: int = BREAK_UNIT_MINUTES,
                  split: int = BREAK_SPLIT_MINUTES) -> int:
    """休息超時分鐘（會併入每月遲到門檻）。

    休息不像上下班要取整到整點／半點 —— 14:31 打休息，就必須在 15:01
    以前打回來，晚一分鐘就算遲到一分鐘。提早回來不會有好處，
    因為扣的還是 30 分鐘整。
    """
    return sum(max(0, g - unit) for g in gaps if 0 < g <= split)


def split_shift_minutes(gaps: list[int], split: int = BREAK_SPLIT_MINUTES) -> int:
    """空檔超過 split 分鐘的不是休息，是分段上班（兩頭班）。

    那段時間人不在店裡，不計薪，也不列入在店時間去換休息，
    但不能算他休息超時。
    """
    return sum(g for g in gaps if g > split)


# ═══════════════════════════════════════════════════════════════════
#  班表與打卡取整
# ═══════════════════════════════════════════════════════════════════

SHIFT_ROUND_MINUTES = 15      # 一般人員的計薪單位：整點、15、30、45 分
#
# 2026-08-20 由半小時改成 15 分鐘 —— 邏輯完全一樣，只是格子變細：
#   9:40 打卡 → 推定 9:45 的班（半小時制會推成 9:30）
#   13:20 下班 → 捨去成 13:15（半小時制會捨到 13:00）
# 對員工比較有利，被捨掉的零頭最多 14 分鐘而不是 29 分鐘。


def round_to_boundary(t: dt.time, minutes: int = SHIFT_ROUND_MINUTES) -> dt.time:
    """把時間取整到最近的整點／半點（四捨五入，.5 進位）。

    只用在「沒有排班資料時推定班別開始時間」：
      09:50 → 10:00　　10:01 → 10:00　　10:16 → 10:30
    """
    total = t.hour * 60 + t.minute
    steps = int(total / minutes + 0.5)          # half-up，不用 round() 的銀行家捨入
    total = (steps * minutes) % (24 * 60)
    return dt.time(total // 60, total % 60)


def _floor_minutes(total: int, minutes: int) -> int:
    return (total // minutes) * minutes


def floor_to_boundary(t: dt.time, minutes: int = SHIFT_ROUND_MINUTES) -> dt.time:
    """下班時間一律**無條件捨去**到整點／半點。

      13:05 → 13:00　　13:29 → 13:00　　13:30 → 13:30　　13:35 → 13:30

    晚幾分鐘走不會多給；真的多做滿半小時才算進去
    （班表 14:00 下班、15:04 打卡 → 算 15:00）。
    """
    total = _floor_minutes(t.hour * 60 + t.minute, minutes)
    return dt.time(total // 60, total % 60)


@dataclass
class ShiftResolution:
    shift_in: Optional[dt.time] = None
    shift_out: Optional[dt.time] = None
    source: str = "推定"            # 排班表 / 人工 / 推定
    effective_in: Optional[dt.time] = None
    effective_out: Optional[dt.time] = None
    late_minutes: int = 0
    early_leave_minutes: int = 0


def resolve_times(punch_in: Optional[dt.time], punch_out: Optional[dt.time],
                  shift_in: Optional[dt.time] = None,
                  shift_out: Optional[dt.time] = None,
                  source: str = "推定",
                  round_minutes: int = SHIFT_ROUND_MINUTES) -> ShiftResolution:
    """把打卡時間對到班表，算出實際計薪時間與遲到分鐘。

    計薪時間以**半小時**為單位：

      上班：一律從**班表開始時間**起算
            → 早到不多給（09:50 打卡、10:00 的班，從 10:00 算）
            → **晚到也不會少算當天時數**
      下班：無條件捨去   13:05 → 13:00　13:29 → 13:00　13:35 → 13:30

    所以晚幾分鐘走不會多給薪水，真的多做滿半小時才算進去
    （班表 14:00 下班、15:04 打卡 → 算 15:00 下班）。

    **遲到不扣當天時數**。遲到分鐘另外記錄（10:01 打卡 → 遲到 1 分），
    只有整個月累計超過門檻（預設 30 分）時才一次扣薪，而且是全額扣。
    這樣「一個月遲到 1 分鐘」不會莫名其妙少領半小時的錢。

    沒有排班資料時，把上班打卡取整到最近的整點／半點當作推定班別；
    這個推定有極限（10:16 會被推定成 10:30 的班），排班表排進來才準。
    """
    res = ShiftResolution(source=source)
    if punch_in is None:
        res.shift_in, res.shift_out = shift_in, shift_out
        res.effective_out = floor_to_boundary(punch_out, round_minutes) \
            if punch_out else None
        return res

    if shift_in is None:
        shift_in = round_to_boundary(punch_in, round_minutes)
        res.source = "推定"
    res.shift_in = shift_in

    late = minutes_between(shift_in, punch_in)
    # minutes_between 會把「早到」誤判成跨午夜的一大段，用 12 小時當分界還原
    if late > 12 * 60:
        late -= 24 * 60
    res.late_minutes = max(0, late)

    # 計薪一律從班表開始 —— 早到不多給，晚到也不在這裡扣，
    # 遲到統一由每月門檻處理（見 payroll.run）
    res.effective_in = shift_in

    res.shift_out = shift_out
    if punch_out:
        res.effective_out = floor_to_boundary(punch_out, round_minutes)
        # 收店班的寬限：22:30 的班在 22:00~22:30 之間打卡，一律算到 22:30。
        # 只會往上補，不會少給 —— 待更久的人照樣走無條件捨去。
        if shift_out and is_close_shift(shift_out) \
                and within_close_grace(punch_out, shift_out):
            res.effective_out = shift_out
        # 取整後若比上班時間還早（例如只待了幾分鐘），當成 0 小時
        raw = minutes_between(punch_in, punch_out)
        eff = minutes_between(res.effective_in, res.effective_out)
        if raw < 12 * 60 and eff > 12 * 60:
            res.effective_out = res.effective_in
    if shift_out and punch_out:
        early = minutes_between(punch_out, shift_out)
        if early > 12 * 60:
            early -= 24 * 60
        res.early_leave_minutes = max(0, early)
        # 已經補到班表結束時間了，就不該再標他早退
        if res.effective_out == shift_out:
            res.early_leave_minutes = 0
    return res


def is_close_shift(shift_out: dt.time) -> bool:
    """這是不是收店班？班表結束在 22:00（含）之後就算。"""
    return shift_out is not None and shift_out.hour >= CLOSE_SHIFT_FROM_HOUR


def within_close_grace(punch_out: dt.time, shift_out: dt.time,
                       grace: int = CLOSE_SHIFT_GRACE_MINUTES) -> bool:
    """打卡時間是否落在「班表結束前 grace 分鐘」到「班表結束」之間。"""
    early = minutes_between(punch_out, shift_out)
    if early > 12 * 60:                     # 跨午夜的誤判還原
        early -= 24 * 60
    return 0 <= early <= grace


# ═══════════════════════════════════════════════════════════════════
#  日結：打卡 → AttendanceDay
# ═══════════════════════════════════════════════════════════════════

def segments_of(punches) -> list[tuple[dt.time, dt.time]]:
    """把同一人同一天的多列打卡整理成 [(上班, 下班)]，依時間排序。

    POS 一天會匯出多列，中間打休息就會斷成兩段：
      10:00 ~ 13:44 / 14:10 ~ 16:13  → 中間 26 分鐘就是休息。
    只留有頭有尾的段落；缺下班卡的列另外在 problem 欄提醒。
    """
    segs = [(p.punch_in, p.punch_out) for p in punches if p.punch_in and p.punch_out]
    segs.sort(key=lambda s: (s[0].hour, s[0].minute))
    return segs


def gaps_of(segments: list[tuple[dt.time, dt.time]]) -> list[int]:
    """相鄰兩段之間的空檔分鐘數。"""
    return [minutes_between(a[1], b[0]) for a, b in zip(segments, segments[1:])]


# 一天最多切成幾段上班。兩頭班（早上一段、晚上一段）是店裡實際會排的，
# 三段以上通常是打卡機出狀況，併成兩段再提醒主管確認。
MAX_DAY_PIECES = 2


def _minute(t: dt.time | None) -> int:
    return t.hour * 60 + t.minute if t else 0


def _bounds(p) -> tuple[dt.time | None, dt.time | None]:
    """一列打卡的頭尾。只打了一邊的，就拿那一邊當頭也當尾。"""
    return (p.punch_in or p.punch_out), (p.punch_out or p.punch_in)


def punch_blocks(punches, split: int = BREAK_SPLIT_MINUTES
                 ) -> list[tuple[dt.time | None, dt.time | None]]:
    """把一天的打卡切成「一段或多段上班」，中間空檔超過 split 就分段。

    回傳每段的 (第一次上班, 最後一次下班)。忘打下班卡的那段回
    (上班時間, None)，讓呼叫端拿班表補 —— 以前有頭沒尾的列在
    segments_of 就被整個丟掉，兩頭班的第二段忘打卡等於整段消失，
    系統會以為他中午就下班了。
    """
    rows = [p for p in punches if p.punch_in or p.punch_out]
    rows.sort(key=lambda p: _minute(_bounds(p)[0]))
    blocks: list[list] = []
    for p in rows:
        prev_end = _bounds(blocks[-1][-1])[1] if blocks else None
        if prev_end is not None and \
                minutes_between(prev_end, _bounds(p)[0]) > split:
            blocks.append([p])
        elif blocks:
            blocks[-1].append(p)
        else:
            blocks.append([p])
    return [_block_bounds(b) for b in blocks]


def _block_bounds(rows: list) -> tuple[dt.time | None, dt.time | None]:
    """一段上班的頭尾。

    以「有頭有尾」的打卡列為準（連打兩次上班卡時取後面那次，和以前一樣），
    只有在**這段最後一列有上班卡卻沒有下班卡**時才回 None —— 那才是真的
    忘了打下班卡，要拿班表來補。
    """
    segs = [(r.punch_in, r.punch_out) for r in rows if r.punch_in and r.punch_out]
    if not segs:
        return rows[0].punch_in, rows[-1].punch_out
    last = rows[-1]
    forgot = last.punch_in and not last.punch_out \
        and _minute(last.punch_in) >= _minute(segs[-1][1])
    return segs[0][0], (None if forgot else segs[-1][1])


def pair_blocks(blocks: list[tuple], shift_segs: list[tuple]) -> list[tuple]:
    """打卡切出來的段落 × 班表的段落 → [(刷卡起, 刷卡迄, 班表起, 班表迄), …]。

    段數一樣就照順序配。打卡的段數**比較多**（班表只排一段、實際跑成兩頭班）
    時，多出來的那段沒有班表，交給 recalc_day 依打卡取整推定。打卡的段數
    **比較少**（兩頭班只打了一段）時，挑開始時間最接近的那段班表來配，
    沒配到的班表段落照樣列出來 —— 那一段完全沒打卡，主管要知道。
    """
    if not blocks:
        return [(None, None, s, e) for s, e in shift_segs] or \
            [(None, None, None, None)]
    if not shift_segs:
        return [(a, b, None, None) for a, b in blocks]
    if len(blocks) >= len(shift_segs):
        return [(a, b, *(shift_segs[i] if i < len(shift_segs) else (None, None)))
                for i, (a, b) in enumerate(blocks)]

    used: set[int] = set()
    out: list[tuple] = []
    for a, b in blocks:
        ref = _minute(a or b)
        best = min((i for i in range(len(shift_segs)) if i not in used),
                   key=lambda i: abs(_minute(shift_segs[i][0]) - ref))
        used.add(best)
        out.append((a, b, *shift_segs[best]))
    out += [(None, None, s, e) for i, (s, e) in enumerate(shift_segs)
            if i not in used]
    out.sort(key=lambda piece: _minute(piece[0] or piece[2]))
    return out


def gap_groups(gaps: list[int] | None, count: int,
               split: int = BREAK_SPLIT_MINUTES
               ) -> tuple[list[list[int]], list[int]]:
    """把一天的空檔分配到各段上班裡。

    回傳（每段的休息空檔, 每段的「不在店」分鐘）。段與段之間那個大空檔
    不屬於任何一段 —— 人根本不在店裡，兩段各自算時數就自然排除了。

    段數比空檔切出來的少（例如主管把兩頭班手改成一段），多出來的大空檔
    併進最後一段當「不在店」，維持舊行為，不會突然多給薪水。
    """
    rest: list[list[int]] = [[] for _ in range(count)]
    away = [0] * count
    i = 0
    for g in gaps or ():
        if g > split:
            if i < count - 1:
                i += 1                  # 這是兩段之間的界線
            else:
                away[i] += g
        else:
            rest[i].append(g)
    return rest, away


def day_pieces(row: AttendanceDay) -> list[tuple]:
    """這一天要分幾段算：[(刷卡起, 刷卡迄, 班表起, 班表迄), …]。"""
    pieces = [(row.punch_in, row.punch_out, row.shift_in, row.shift_out)]
    if any((row.punch_in2, row.punch_out2, row.shift_in2, row.shift_out2)):
        pieces.append((row.punch_in2, row.punch_out2,
                       row.shift_in2, row.shift_out2))
    return pieces


@dataclass
class DayCheck:
    """一天的出勤數字「和目前規則算出來的」有沒有出入。"""
    stale: bool = False               # 重新核算之後數字會變
    manual_break: int = 0             # 手動填的休息分鐘
    auto_break: int = 0               # 自動算出來會是幾分（和手動值不同才填）

    @property
    def break_differs(self) -> bool:
        return self.auto_break != self.manual_break


_RECALC_FIELDS = (
    # work_date 本身不參與重算，但 recalc_day 要靠它判斷「這一天屬於哪個月」
    # —— 2026-09 才生效的津貼會影響時薪，進而影響加班費。
    "work_date",
    "day_type", "punch_in", "punch_out", "punch_in2", "punch_out2",
    "shift_in", "shift_out", "shift_in2", "shift_out2", "shift_source",
    "break_minutes", "break_late_minutes", "break_manual", "extra_minutes",
)
_COMPARE_FIELDS = ("break_minutes", "break_late_minutes", "actual_hours",
                   "normal_hours", "ot_hours", "late_minutes",
                   "early_leave_minutes")


def check_days(session: Session, period,
               round_minutes: int = SHIFT_ROUND_MINUTES,
               no_break_hour: int = NO_BREAK_START_HOUR) -> dict[int, DayCheck]:
    """哪幾天的數字和「用目前規則重算」的結果對不起來。

    出勤表上的休息、時數、加班費都是**核算當下的快照**。規則改過、程式
    更新過之後畫面不會自己變 —— 以前完全沒有提示，主管看到的是舊數字，
    只會覺得「修了半天問題還在」。

    另外找出「休息分鐘是手動填的，而且和自動算出來不一樣」的日子。那一格
    一旦手動改過就永遠不再重算，舊規則留下的數字會一直卡在那裡。

    **只在記憶體裡試算，不會動到資料庫。**
    """
    from types import SimpleNamespace

    rows = list(session.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == period.id)).all())
    if not rows:
        return {}
    employees = {e.id: e for e in session.scalars(select(Employee)).all()}

    grouped: dict[tuple[int, dt.date], list] = {}
    for pr in session.scalars(select(PunchRecord).where(
            PunchRecord.period_id == period.id,
            PunchRecord.employee_id.is_not(None))).all():
        grouped.setdefault((pr.employee_id, pr.work_date), []).append(pr)

    out: dict[int, DayCheck] = {}
    for row in rows:
        emp = employees.get(row.employee_id)
        if emp is None:
            continue
        gaps = gaps_of(segments_of(grouped.get((row.employee_id,
                                                row.work_date), [])))

        def _try(**over) -> SimpleNamespace:
            clone = SimpleNamespace(**{f: getattr(row, f) for f in _RECALC_FIELDS})
            clone.__dict__.update(over)
            recalc_day(clone, emp, round_minutes, list(gaps), no_break_hour)
            return clone

        chk = DayCheck()
        fresh = _try()
        chk.stale = any(getattr(fresh, f) != getattr(row, f)
                        for f in _COMPARE_FIELDS)
        if row.break_manual:
            chk.manual_break = row.break_minutes or 0
            chk.auto_break = _try(break_manual=False).break_minutes
        if chk.stale or chk.break_differs:
            out[row.id] = chk
    return out


def split_pending_days(session: Session, period) -> set[int]:
    """「班表或打卡其實是兩頭班，但這一列手改過、還停在一段」的出勤日 id。

    手改過的列，重新核算會保留主管填的刷卡與班表（他填的就是最終值），
    所以升級之前改過的兩頭班不會自己長出第二段。這裡把它們挑出來，
    畫面上標一下，主管才知道要按「還原」或自己補第二段。
    """
    rows = list(session.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == period.id,
        AttendanceDay.manual.is_(True))).all())
    rows = [r for r in rows
            if not any((r.punch_in2, r.punch_out2, r.shift_in2, r.shift_out2))]
    if not rows:
        return set()

    shifts = load_shifts(session, period.year, period.month)
    grouped: dict[tuple[int, dt.date], list] = {}
    for pr in session.scalars(select(PunchRecord).where(
            PunchRecord.period_id == period.id,
            PunchRecord.employee_id.is_not(None))).all():
        grouped.setdefault((pr.employee_id, pr.work_date), []).append(pr)

    out = set()
    for r in rows:
        key = (r.employee_id, r.work_date)
        shift = shifts.get(key)
        two_roster = bool(shift and shift.start_time2 and shift.end_time2)
        if two_roster or len(punch_blocks(grouped.get(key, []))) > 1:
            out.add(r.id)
    return out


def gaps_for(session: Session, row: AttendanceDay) -> list[int]:
    """重新從打卡紀錄取出某一天的空檔（還原按鈕會用到）。"""
    punches = session.scalars(select(PunchRecord).where(
        PunchRecord.period_id == row.period_id,
        PunchRecord.employee_id == row.employee_id,
        PunchRecord.work_date == row.work_date)).all()
    return gaps_of(segments_of(punches))


# 連續出勤到第幾天開始在畫面上提醒（純提示，不影響任何金額）
#
# 店裡採**四週變形工時**（勞基法 §30-1，餐飲業為指定行業）：
#   每 2 週內至少 2 日例假、每 4 週內例假＋休息日至少 8 日
# 沒有「每 7 日一定要休一天」這條，所以連上第 6、7 天在法律上就是普通
# 工作日，不必給加班費 —— 這裡只把連續天數算出來給主管看，不動日別。
CONSECUTIVE_NOTICE_DAY = 8


def worked_dates(session: Session, emp_ids: set[int],
                 since: dt.date, until: dt.date) -> dict[int, set[dt.date]]:
    """每位員工在這段期間內「有出勤」的日期。

    連續天數要跨月、跨年接續算，所以不能只看本期間 —— 這裡直接掃
    出勤紀錄與排班表兩邊：打卡是主要依據，排班表用來核對
    （臨時被叫回店裡幫忙不一定排在班表上，但一樣是連續出勤）。
    """
    out: dict[int, set[dt.date]] = {i: set() for i in emp_ids}
    if not emp_ids:
        return out

    rows = session.execute(
        select(AttendanceDay.employee_id, AttendanceDay.work_date)
        .where(AttendanceDay.employee_id.in_(emp_ids),
               AttendanceDay.work_date >= since, AttendanceDay.work_date <= until,
               AttendanceDay.actual_hours > 0)).all()
    for emp_id, day in rows:
        out[emp_id].add(day)

    rows = session.execute(
        select(PunchRecord.employee_id, PunchRecord.work_date)
        .where(PunchRecord.employee_id.in_(emp_ids),
               PunchRecord.work_date >= since, PunchRecord.work_date <= until,
               PunchRecord.punch_in.is_not(None))).all()
    for emp_id, day in rows:
        out[emp_id].add(day)
    return out


def consecutive_index(days: set[dt.date], day: dt.date, limit: int = 40) -> int:
    """這天是連續出勤的第幾天（自己算第 1 天）。"""
    if day not in days:
        return 0
    n, cur = 1, day - dt.timedelta(days=1)
    while cur in days and n < limit:
        n += 1
        cur -= dt.timedelta(days=1)
    return n


def load_shifts(session: Session, year: int, month: int
                ) -> dict[tuple[int, dt.date], WorkShift]:
    """載入當月排班表，鍵為 (員工, 日期)。"""
    start = dt.date(year, month, 1)
    end = dt.date(year + (month == 12), (month % 12) + 1, 1)
    rows = session.scalars(select(WorkShift).where(WorkShift.work_date >= start,
                                                   WorkShift.work_date < end)).all()
    return {(s.employee_id, s.work_date): s for s in rows}


def rebuild_attendance(session: Session, period: PayPeriod,
                       keep_manual: bool = True,
                       round_minutes: int = SHIFT_ROUND_MINUTES,
                       no_break_hour: int = NO_BREAK_START_HOUR) -> dict:
    """把當期打卡紀錄整理成一人一天一筆，並算出遲到與加班費。

    手動改過的日子（manual）處理方式：**保留主管填的「輸入」，
    但每次都重新計算「輸出」**。

      保留：刷卡起訖、班表起訖、日別、休息分鐘、備註 ← 主管填的就是最終值
      重算：實際／正常／加班時數、加班費、遲到、休息超時

    以前是整列跳過，結果主管只要改過某天的備註，那天的加班費就永遠
    停在舊版算法，程式怎麼修都到不了那一列。
    """
    holidays = load_holidays(session, period.year, period.month)
    shifts = load_shifts(session, period.year, period.month)

    existing = {(a.employee_id, a.work_date): a for a in session.scalars(
        select(AttendanceDay).where(AttendanceDay.period_id == period.id)).all()}
    manual_keys = {k for k, v in existing.items() if v.manual} if keep_manual else set()

    punches = session.scalars(
        select(PunchRecord)
        .where(PunchRecord.period_id == period.id, PunchRecord.employee_id.is_not(None))
        .order_by(PunchRecord.employee_id, PunchRecord.work_date, PunchRecord.punch_in)
    ).all()

    employees = {e.id: e for e in session.scalars(select(Employee)).all()}

    grouped: dict[tuple[int, dt.date], list[PunchRecord]] = {}
    for p in punches:
        grouped.setdefault((p.employee_id, p.work_date), []).append(p)

    stats = {"days": 0, "employees": set(), "warnings": [], "removed": 0,
         "absent": 0, "forgot": 0, "consecutive": 0, "split": 0,
         "split_pending": 0}

    # 排班有排、但當天完全沒有打卡紀錄的日子也要列出來，
    # 否則缺工會整個從畫面上消失。
    month_start = dt.date(period.year, period.month, 1)
    month_end = dt.date(period.year + (period.month == 12),
                        (period.month % 12) + 1, 1) - dt.timedelta(days=1)
    absent_keys = {k for k in shifts
                   if k not in grouped and k[0] in employees
                   and month_start <= k[1] <= month_end}

    for key in sorted(grouped) + sorted(absent_keys):
        is_manual = key in manual_keys
        emp_id, work_date = key
        emp = employees.get(emp_id)
        if emp is None:
            continue
        plist = grouped.get(key, [])
        shift = shifts.get(key)

        segs = segments_of(plist)
        gaps = gaps_of(segs)

        # ── 把一天切成一段或兩段上班（兩頭班）─────────────
        blocks = punch_blocks(plist)
        if len(blocks) > MAX_DAY_PIECES:
            # 三段以上（很少見，通常是打卡機出狀況）：後面的併成一段，
            # 中間的空檔照舊當成不計薪的「不在店」時間
            blocks = blocks[:MAX_DAY_PIECES - 1] + \
                [(blocks[MAX_DAY_PIECES - 1][0], blocks[-1][1])]
            stats["warnings"].append(
                f"{emp.name}（{emp.code}） {work_date} 打卡切出三段以上，"
                f"已併成兩段計算，請確認打卡紀錄")

        shift_segs: list[tuple[dt.time, dt.time]] = []
        if shift:
            shift_segs.append((shift.start_time, shift.end_time))
            if shift.start_time2 and shift.end_time2:
                shift_segs.append((shift.start_time2, shift.end_time2))

        pieces = pair_blocks(blocks, shift_segs)

        # ── 打卡不完整的處理（每一段各自看）────────────────
        flag = None
        if not plist:
            flag = "排班未出勤"
            stats["absent"] += 1
            stats["warnings"].append(
                f"{emp.name}（{emp.code}） {work_date} 排了班但沒有打卡紀錄，"
                f"請確認是請假、缺工還是打卡有問題")
        else:
            filled = []
            for n, (pin, pout, sin, sout) in enumerate(pieces):
                where = "" if len(pieces) == 1 else f"第 {n + 1} 段 "
                if pin is None and pout is None:
                    if sin and sout:
                        stats["warnings"].append(
                            f"{emp.name}（{emp.code}） {work_date} 班表排了"
                            f"{sin:%H:%M}-{sout:%H:%M} 這段，卻完全沒有打卡，"
                            f"時數先算 0，請確認")
                    filled.append((pin, pout, sin, sout))
                    continue
                if pout is None:
                    if sout:
                        pout = sout                # 用班表的下班時間補上
                        flag = flag or "忘打卡"
                        stats["forgot"] += 1
                        stats["warnings"].append(
                            f"{emp.name}（{emp.code}） {work_date} {where}"
                            f"沒打下班卡，已先用班表的 {sout:%H:%M} 計算，請確認")
                    else:
                        flag = flag or "未打下班卡"
                        stats["warnings"].append(
                            f"{emp.name}（{emp.code}） {work_date} {where}"
                            f"沒打下班卡，而且當天沒有排班可以參考，"
                            f"時數先算 0，請人工補")
                elif pin is None:
                    if sin:
                        pin = sin                  # 和下班一樣，優先看班表
                        flag = flag or "忘打卡"
                        stats["forgot"] += 1
                        stats["warnings"].append(
                            f"{emp.name}（{emp.code}） {work_date} {where}"
                            f"沒打上班卡，已先用班表的 {sin:%H:%M} 計算，請確認")
                    else:
                        flag = flag or "未打上班卡"
                        stats["warnings"].append(
                            f"{emp.name}（{emp.code}） {work_date} {where}"
                            f"沒打上班卡，而且當天沒有排班可以參考，"
                            f"時數先算 0，請人工補")
                filled.append((pin, pout, sin, sout))
            pieces = filled

        if len(pieces) > 1:
            stats["split"] += 1

        row = existing.get(key)
        if row is not None and is_manual and len(pieces) > 1 and not any(
                (row.punch_in2, row.punch_out2,
                 row.shift_in2, row.shift_out2)):
            # 手改過的列不會被覆蓋（主管填的就是最終值），所以升級前改過的
            # 兩頭班不會自己長出第二段。不動它，但一定要講出來。
            stats["split_pending"] += 1
            stats["warnings"].append(
                f"{emp.name}（{emp.code}） {work_date} 班表或打卡其實是兩頭班，"
                f"但這一列你手改過，系統保留你填的內容沒有動它，還是照一段算。"
                f"要改成兩段請按那一列的「還原」，或按「兩頭班」自己補第二段")
        if row is None:
            row = AttendanceDay(period_id=period.id, employee_id=emp_id,
                                work_date=work_date)
            session.add(row)
            existing[key] = row

        # 刷卡時間跟班表、日別一樣屬於「主管填的輸入」：手改過就以主管為準，
        # 重新匯入打卡檔也不會蓋掉。要退回 POS 原始值請按該列的「還原」。
        if not is_manual:
            row.punch_in, row.punch_out = pieces[0][0], pieces[0][1]
            row.punch_in2, row.punch_out2 = \
                (pieces[1][0], pieces[1][1]) if len(pieces) > 1 else (None, None)
            row.attendance_flag = flag

        # 手動改過的日子：日別、班表、休息分鐘都是主管填的，保留不動；
        # 其餘一律重新套用目前的規則。
        if not is_manual:
            row.day_type = day_type_for(session, work_date, holidays)
            # 排班表優先；沒有排班的日子由 recalc_day 依打卡取整推定
            row.shift_in, row.shift_out = pieces[0][2], pieces[0][3]
            row.shift_in2, row.shift_out2 = \
                (pieces[1][2], pieces[1][3]) if len(pieces) > 1 else (None, None)
            row.shift_source = "排班表" if shift else None

        recalc_day(row, emp, round_minutes, gaps, no_break_hour)
        stats["days"] += 1
        stats["employees"].add(emp_id)

    session.flush()

    # ── 連續出勤天數：只記錄，不改日別、不影響薪資 ──────────────
    # 四週變形工時下，連上第 6、7 天就是普通工作日（見 CONSECUTIVE_NOTICE_DAY）。
    # 要讓某一天用休息日／例假日倍率，請到「設定 → 假日認定」指定。
    # 跨月、跨年都要接續算，所以往前多看 40 天的出勤紀錄。
    touched = {k[0] for k in existing}
    history = worked_dates(session, touched,
                           month_start - dt.timedelta(days=40), month_end)
    for key, row in existing.items():
        n = consecutive_index(history.get(key[0], set()), key[1])
        row.consecutive_day = n
        if n >= CONSECUTIVE_NOTICE_DAY:
            stats["consecutive"] += 1

        # 舊版會把連續第 6、7 天自動翻成「休息日」。沒手改過的日子在上面
        # 已經被重算回平日，但**手改過的日子日別是保留的** —— 那個休息日
        # 其實是舊程式填的、不是主管選的，留著就會一直多付加班費。
        if (row.manual and row.day_type in ("休息日", "例假日")
                and key[1] not in holidays):
            emp = employees.get(key[0])
            stats["warnings"].append(
                f"{emp.name if emp else key[0]} {key[1]} 是手改的「{row.day_type}」，"
                f"但「假日認定」沒有登錄這一天。四週變形工時下連續出勤不會自動"
                f"變成休息日 —— 請確認這天是否真的要用假日倍率，"
                f"不用的話請按該列的「還原」")

    # 已經沒有打卡紀錄的出勤日要刪掉。
    # 主管匯錯檔案重匯時，舊的出勤日如果留著，時數會一直累積在薪資裡。
    for key, row in list(existing.items()):
        if key in grouped or key in absent_keys:
            continue
        if row.manual:
            emp = employees.get(key[0])
            stats["warnings"].append(
                f"{emp.name if emp else key[0]} {key[1]} 已無打卡紀錄，"
                f"但因為是手動修改過的日期，系統保留未刪除，請自行確認")
            continue
        session.delete(row)
        stats["removed"] += 1

    session.flush()
    stats["employees"] = len(stats["employees"])
    return stats


def recalc_day(row: AttendanceDay, emp: Employee,
               round_minutes: int = SHIFT_ROUND_MINUTES,
               gaps: list[int] | None = None,
               no_break_hour: int = NO_BREAK_START_HOUR) -> None:
    """重算單日的時數、遲到與加班費（手動修改班表後也走這裡）。

    **兩頭班（2 段班）是兩段各自算的**。9:30-13:30 下班、17:30-22:30 再回來
    的人，中間四個小時人不在店裡，不能併成「連續上了 13 小時」去推算休息 ——
    那樣會扣到第二次休息，一天多扣 30 分鐘。正確的算法是每段各自判斷：
    第一段 4 小時不扣、第二段下午 3 點後開始也不扣，那天就是 0 分。

    勾選「每分鐘計薪」的人員（老闆、主管這類不打休息卡的）走另一套：
    打卡幾點幾分就從幾點幾分算，不取整、不算遲到早退，休息改成
    「在店滿 4.5 小時扣 30 分，一天最多 30 分」（兩段班也一樣是一天 30 分）。
    加班、假日倍率、勞健保全部與一般人員相同。

    一般人員的休息分兩種情形：
      · **有打休息卡** → 照實際空檔算，加總後無條件進位到 30 分的整數倍
        （休息 20 分扣 30、45 分扣 60）
      · **沒打休息卡** → 依在店時間推算（每滿 4 小時扣 30 分鐘整）

    打卡空檔另外還做兩件事：
      · 空檔超過 30 分鐘 → 超出的部分記「休息超時」，併入每月遲到門檻
      · 空檔超過 60 分鐘 → 兩段之間的界線；沒有第二段可以放時就退回舊做法，
        當成不計薪的「不在店」時間

    gaps＝當天打卡的空檔分鐘數；None 表示呼叫端沒提供，沿用既有值。
    主管手動填過休息分鐘的日子，以主管填的為準。

    row.extra_minutes 是主管手動加給的分鐘，會直接加進計薪時間。
    """
    per_minute = bool(getattr(emp, "per_minute_pay", False))
    pieces = day_pieces(row)
    rest_gaps, away = gap_groups(gaps, len(pieces))

    spans: list[int] = []
    evenings: list[bool] = []
    ins: list[dt.time | None] = []
    outs: list[dt.time | None] = []
    late = early = 0

    for i, (pin, pout, sin, sout) in enumerate(pieces):
        res = resolve_times(pin, pout, sin, sout,
                            row.shift_source or "推定", round_minutes)
        if i == 0:
            row.shift_in, row.shift_source = res.shift_in, res.source
        else:
            row.shift_in2 = res.shift_in
        if per_minute:
            # 每分鐘計薪：打卡幾點幾分就從幾點幾分算，不取整、不算遲到早退。
            # 班表照樣留著（忘打卡時要拿來補），只是不參與計薪。
            eff_in, eff_out = pin, pout
        else:
            eff_in, eff_out = res.effective_in, res.effective_out
            late += res.late_minutes
            early += res.early_leave_minutes
        ins.append(eff_in)
        outs.append(eff_out)
        spans.append(minutes_between(eff_in, eff_out)
                     if (eff_in and eff_out) else 0)
        # 下午 3 點之後才開始上班的那一段，整段都不扣休息（逐段判斷：
        # 兩頭班的第二段從 17:30 開始，就算第一段是早上的也照樣適用）
        evenings.append(not per_minute and eff_in is not None
                        and eff_in.hour >= no_break_hour)

    # 這一天對外就是「第一次上班」到「最後一次下班」
    row.effective_in = next((t for t in ins if t), None)
    row.effective_out = next((t for t in reversed(outs) if t), None)
    row.late_minutes = late
    row.early_leave_minutes = early

    if gaps is None:
        # 呼叫端沒提供空檔資訊（不等於「沒有空檔」），沿用既有的休息分鐘
        row.break_late_minutes = row.break_late_minutes or 0
        net = max(0, sum(spans) - (row.break_minutes or 0))
    else:
        autos: list[int] = []
        overrun = 0
        for i, span in enumerate(spans):
            in_store = max(0, span - away[i])
            punched = punched_break_minutes(rest_gaps[i])
            if evenings[i]:
                auto = 0                # 晚班不扣休息（不在店的空檔仍不計薪）
            elif per_minute:
                auto = per_minute_break_minutes(in_store)
            elif punched:
                auto = punched          # 有打休息卡 → 照打卡算，比推算準
            else:
                auto = auto_break_minutes(in_store)   # 沒打卡才依在店時間推算
            autos.append(auto)
            # 每分鐘計薪的人不打休息卡；晚班沒有休息時段，也就沒有「休息超時」
            if not (per_minute or evenings[i]):
                overrun += break_overrun(rest_gaps[i])

        # 每分鐘計薪的人一天最多就是 30 分 —— 兩段班不會變成扣兩次
        excess = max(0, sum(autos) - PER_MINUTE_BREAK_MAX) if per_minute else 0
        for i in range(len(autos) - 1, -1, -1):
            cut = min(autos[i], excess)
            autos[i] -= cut
            excess -= cut

        row.break_late_minutes = overrun
        if row.break_manual:
            # 主管自己改過休息分鐘就照他的
            net = max(0, sum(spans) - (row.break_minutes or 0))
        else:
            row.break_minutes = sum(away) + sum(autos)
            net = sum(max(0, spans[i] - away[i] - autos[i])
                      for i in range(len(spans)))

    # 主管手動加給的分鐘直接加進計薪時間，不受下班無條件捨去的半小時單位影響 ——
    # 這一欄就是為了補回被捨去的那幾分鐘（22:30 該收店、忙到 22:45 → 填 15）。
    # 加完之後照樣走底下的正常／加班拆分，所以超過 8 小時的部分一樣算加班。
    net += max(0, row.extra_minutes or 0)
    row.actual_hours = ceil2(net / 60) if net else 0.0

    if row.day_type in ("平日", "颱風假", "店休"):
        # 颱風假、店休是「停班」，不是「不給薪」：沒來的人 actual_hours 本來就是 0，
        # 但有進店打卡的人照平日給薪，超過 8 小時一樣算延長工時。
        row.normal_hours = min(row.actual_hours, STANDARD_DAY_HOURS)
        row.ot_hours = round(max(0.0, row.actual_hours - STANDARD_DAY_HOURS), 2)
    else:
        # 休息日 / 例假日 / 國定假日出勤，全部時數都算加班
        row.normal_hours = 0.0
        row.ot_hours = row.actual_hours

    bd = calc_overtime_pay(row.day_type, row.ot_hours,
                           emp.effective_hourly_at(row.work_date.year,
                                                   row.work_date.month),
                           emp.is_fulltime)
    row.ot_pay = bd.total
    row.ot_pay_holiday = bd.holiday_within_8
    row.ot_detail = json.dumps(bd.segments, ensure_ascii=False)


# ═══════════════════════════════════════════════════════════════════
#  月結彙總
# ═══════════════════════════════════════════════════════════════════

@dataclass
class MonthlyAttendance:
    normal_hours: float = 0.0
    ot_hours: float = 0.0
    ot_pay: Decimal = Decimal(0)
    ot_pay_holiday: Decimal = Decimal(0)   # 國定假日加給（免稅）
    ot_tax_free: Decimal = Decimal(0)      # 平日免稅加班費
    ot_taxable: Decimal = Decimal(0)
    days_worked: int = 0
    late_minutes: int = 0                  # 當月累計遲到分鐘（含休息超時）
    arrive_late_minutes: int = 0           # 其中：上班遲到
    break_late_minutes: int = 0            # 其中：休息超過 30 分鐘
    late_days: int = 0                     # 遲到天數
    break_minutes: int = 0                 # 當月休息合計（不計薪）


def summarize(session: Session, period: PayPeriod, emp: Employee,
              tax_free_hours: float = 46.0) -> MonthlyAttendance:
    """彙總單一員工當月出勤，並拆出免稅／應稅加班費。

    免稅上限（所得稅法施行細則 §10、勞基法 §32）：
      · 國定假日出勤加發的工資，全額免稅
      · 平日延長工時，每月 46 小時內免稅
    上限金額以「前 2 小時 1.34 倍 + 其後 1.67 倍」的平均結構換算，
    與原 Excel 的 AR 欄一致。
    """
    rows = session.scalars(select(AttendanceDay).where(
        AttendanceDay.period_id == period.id,
        AttendanceDay.employee_id == emp.id)).all()

    m = MonthlyAttendance()
    for r in rows:
        m.normal_hours += r.normal_hours or 0
        m.ot_hours += r.ot_hours or 0
        m.ot_pay += Decimal(r.ot_pay or 0)
        m.ot_pay_holiday += Decimal(r.ot_pay_holiday or 0)
        if (r.actual_hours or 0) > 0:
            m.days_worked += 1
        m.break_minutes += r.break_minutes or 0
        # 上班遲到與休息超時累加到同一個池子，一起適用每月 30 分鐘的門檻
        day_late = (r.late_minutes or 0) + (r.break_late_minutes or 0)
        if day_late > 0:
            m.arrive_late_minutes += r.late_minutes or 0
            m.break_late_minutes += r.break_late_minutes or 0
            m.late_minutes += day_late
            m.late_days += 1

    m.normal_hours = round(m.normal_hours, 2)
    m.ot_hours = round(m.ot_hours, 2)

    hourly = emp.effective_hourly_at(period.year, period.month)
    half = Decimal(str(tax_free_hours / 2))
    cap = ceil0(hourly * Decimal("1.34") * half) + ceil0(hourly * Decimal("1.67") * half)

    weekday_ot = m.ot_pay - m.ot_pay_holiday
    m.ot_tax_free = min(cap, weekday_ot) if weekday_ot > 0 else Decimal(0)
    m.ot_taxable = m.ot_pay - m.ot_pay_holiday - m.ot_tax_free
    return m
