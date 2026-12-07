# -*- coding: utf-8 -*-
"""排班表：班別範本、整月網格存檔、Excel／CSV 匯入匯出。

排班的介面是一張「員工 × 日期」的網格，操作方式是先選班別再點格子。
這裡負責把網格存回資料庫，以及和 Excel 互轉。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
from dataclasses import dataclass, field

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..models import Employee, PayPeriod, ShiftTemplate, WorkShift

# 匯入時第一次啟動用的預設班別，主管可以自己改
DEFAULT_TEMPLATES: list[tuple[str, str, str]] = [
    ("早班", "09:30", "15:00"),
    ("中班", "10:00", "18:30"),
    ("晚班", "17:00", "22:30"),
    ("全天", "10:00", "22:00"),
]

# 「休」以外，這些字也當作沒排班
OFF_WORDS = {"", "-", "—", "休", "休假", "公休", "off", "OFF", "x", "X", "／", "/"}

_TIME = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{2})")


def ensure_defaults(session: Session) -> None:
    if session.scalars(select(ShiftTemplate)).first() is None:
        for i, (name, start, end) in enumerate(DEFAULT_TEMPLATES):
            session.add(ShiftTemplate(name=name, start_time=_t(start),
                                      end_time=_t(end), sort=i))
        session.flush()


def templates(session: Session) -> list[ShiftTemplate]:
    return list(session.scalars(
        select(ShiftTemplate).where(ShiftTemplate.active.is_(True))
        .order_by(ShiftTemplate.sort, ShiftTemplate.id)).all())


def _t(raw: str) -> dt.time | None:
    m = _TIME.search(raw or "")
    if not m:
        return None
    return dt.time(int(m.group(1)) % 24, int(m.group(2)))


# 一天最多存兩段班。真的排到三段的話，第三段之後只能請主管自己分開填。
MAX_SEGMENTS = 2


def parse_cell(raw, tpl_by_name: dict[str, ShiftTemplate]
               ) -> list[tuple[dt.time, dt.time]]:
    """一格的內容 → [(上班, 下班), …]。看不懂或代表休假就回空 list。

    吃得下：
      早班                        → 用班別範本的時間
      10:00-18:30                 → 直接指定（-、~、～、—、到 都可以）
      10:00〜18:30                → 同上
      10:00-13:30  17:00-22:30    → **兩頭班（2 段班）**，回兩段
      休 / 空白 / -               → 沒排班

    店裡的班表就是把兩段寫在同一格、中間用空白隔開。以前只取前兩個
    時間，等於把 17:00-22:30 那段整個丟掉：班表迄變成 13:30，晚上的
    工時、收店寬限、休息全部跟著錯。
    """
    if raw is None:
        return []
    text = str(raw).strip()
    if text in OFF_WORDS:
        return []

    tpl = tpl_by_name.get(text)
    if tpl:
        return [(tpl.start_time, tpl.end_time)]

    times = [dt.time(int(h) % 24, int(m)) for h, m in _TIME.findall(text)]
    # 「早班 10:00-18:30」這種前面帶名稱的，上面已經抓到時間了；
    # 落單的最後一個時間無法判斷起訖，直接丟掉。
    return [(times[i], times[i + 1]) for i in range(0, len(times) - 1, 2)]


# ═══════════════════════════════════════════════════════════════════
#  存檔
# ═══════════════════════════════════════════════════════════════════

@dataclass
class SaveResult:
    added: int = 0
    updated: int = 0
    removed: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def changed(self) -> int:
        return self.added + self.updated + self.removed


def save_grid(session: Session, period: PayPeriod,
              cells: dict[tuple[int, dt.date],
                          list[tuple[dt.time, dt.time]] | None],
              source: str = "人工") -> SaveResult:
    """把整月網格寫回資料庫。

    cells 的 key 是 (員工, 日期)，value 是 [(上班, 下班), …]，空的（或 None）
    代表休。兩頭班就是兩段，存進 start_time2 / end_time2。
    只處理 cells 裡出現過的格子，沒送上來的日期不動 —— 這樣部分匯入
    （例如只上傳下半個月）不會把其他日子清掉。
    """
    res = SaveResult()
    existing = {(s.employee_id, s.work_date): s for s in session.scalars(
        select(WorkShift).where(
            WorkShift.work_date >= dt.date(period.year, period.month, 1),
            WorkShift.work_date < _next_month(period))).all()}

    for (emp_id, day), value in sorted(cells.items(), key=lambda kv: kv[0][1]):
        row = existing.get((emp_id, day))
        segs = list(value or ())
        if len(segs) > MAX_SEGMENTS:
            res.problems.append(
                f"{day} 有 {len(segs)} 段班，只存得下前 {MAX_SEGMENTS} 段，"
                f"其餘請人工確認")
            segs = segs[:MAX_SEGMENTS]
        if not segs:
            if row is not None:
                session.delete(row)
                res.removed += 1
            continue
        (start, end), (start2, end2) = segs[0], segs[1] if len(segs) > 1 \
            else (None, None)
        want = (start, end, start2, end2)
        if row is None:
            session.add(WorkShift(employee_id=emp_id, work_date=day,
                                  start_time=start, end_time=end,
                                  start_time2=start2, end_time2=end2,
                                  source=source))
            res.added += 1
        elif (row.start_time, row.end_time,
              row.start_time2, row.end_time2) != want:
            (row.start_time, row.end_time,
             row.start_time2, row.end_time2) = want
            row.source = source
            res.updated += 1
        # 時間沒變就什麼都不動，**特別是不要改 source**。
        # 以前按一次「儲存排班」會把整個月所有人的來源都寫成「人工」，
        # 事後就分不出哪幾格是 Excel 匯進來的、哪幾格是在畫面上點出來的 ——
        # 排班被誤觸時完全查不出來。
    session.flush()
    return res


def _next_month(period: PayPeriod) -> dt.date:
    return dt.date(period.year + (period.month == 12), (period.month % 12) + 1, 1)


def days_of(period: PayPeriod) -> list[dt.date]:
    start = dt.date(period.year, period.month, 1)
    end = _next_month(period)
    return [start + dt.timedelta(days=i) for i in range((end - start).days)]


def load_grid(session: Session, period: PayPeriod
              ) -> dict[tuple[int, dt.date], WorkShift]:
    rows = session.scalars(select(WorkShift).where(
        WorkShift.work_date >= dt.date(period.year, period.month, 1),
        WorkShift.work_date < _next_month(period))).all()
    return {(s.employee_id, s.work_date): s for s in rows}


# ═══════════════════════════════════════════════════════════════════
#  匯入
# ═══════════════════════════════════════════════════════════════════

@dataclass
class ImportResult:
    cells: int = 0
    split_cells: int = 0          # 其中有幾格是兩頭班（2 段班）
    matched_employees: int = 0
    unknown: set[str] = field(default_factory=set)
    problems: list[str] = field(default_factory=list)
    days: set[dt.date] = field(default_factory=set)      # 實際匯進來的日期
    save: SaveResult | None = None


def _rows_from_bytes(content: bytes, filename: str) -> list[list]:
    """xlsx / csv 都轉成同一種二維陣列。"""
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        # **每一頁都讀**。店裡的班表是一個活頁簿裝一整年（2026.01 … 2026.09），
        # 而且一週跨月的那幾天會落在隔壁那一頁：8/1、8/2 在七月那頁、
        # 8/31 在九月那頁。以前只讀 wb.active（Excel 存檔時剛好停在哪一頁），
        # 所以同一份檔案今天匯得進去、明天匯不進去，跨月那幾天則永遠漏掉。
        out: list[list] = []
        for ws in wb.worksheets:
            if out:
                out.append([])          # 分頁之間空一列，兩塊才不會黏在一起
            out.extend([c for c in row] for row in ws.iter_rows(values_only=True))
        wb.close()
        return out

    text = None
    for enc in ("utf-8-sig", "utf-8", "big5", "cp950"):
        try:
            text = content.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("無法辨識檔案編碼，請另存為 UTF-8 的 CSV 或直接上傳 .xlsx")
    return [list(r) for r in csv.reader(io.StringIO(text))]


def _cell_text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, dt.time):
        return v.strftime("%H:%M")
    if isinstance(v, dt.datetime):
        return v.strftime("%H:%M")
    return str(v).strip()


def _looks_like_day(v) -> bool:
    """這一格看起來像不像「日期欄」的表頭。

    只用來判斷哪一列是表頭 —— 這裡不管是不是本月，否則像
    「7/1, 8/1, 7/3」這種跨月的表頭會被誤判成不是排班表。
    """
    if isinstance(v, (dt.date, dt.datetime)):
        return True
    text = _cell_text(v)
    if not text:
        return False
    text = (re.match(r"[^(（]*", text).group(0).strip() or text)
    return bool(re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", text)
                or re.fullmatch(r"\d{1,2}\s*[/月-]\s*\d{1,2}\s*日?", text)
                or (re.fullmatch(r"0*(\d{1,2})\s*日?", text)
                    and 1 <= int(re.sub(r"\D", "", text) or 0) <= 31))


_WEEKDAYS = set("一二三四五六日") | {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}


def _is_weekday_row(row: list) -> bool:
    """星期那一列（一 二 三 四 五 六 日）—— 不是員工，別當成「查無此人」。"""
    texts = [t for c in row if (t := _cell_text(c))]
    return bool(texts) and all(t in _WEEKDAYS for t in texts)


def _day_columns(row: list) -> int:
    """這一列有幾格看起來像日期。用來認出「網格式的表頭列」。"""
    return sum(1 for c in row if _looks_like_day(c))


def _find_blocks(rows: list[list]) -> list[int]:
    """找出所有「網格式表頭列」的位置。

    主管的班表是**一週一塊、上下堆疊**的（一個月四到五塊），每一塊都有
    自己的日期表頭：

        編號 | 日期 | 7/6 | | 7/7 | | …      ← 表頭（日期橫跨兩欄）
             |      | 一  | | 二  | | …      ← 星期，跳過
        1    | 羅俊淦| 休  | | 休  | | …
        …
        （空白列）
        編號 | 日期 | 7/13| | 7/14| | …      ← 下一塊

    所以不能只找一列表頭就把後面全部當資料，要把每一塊都找出來。
    """
    return [i for i, row in enumerate(rows) if _day_columns(row) >= 2]


def _find_header(rows: list[list]) -> tuple[int | None, bool]:
    """找出表頭在第幾列，以及是不是逐列式。

    不能直接假設第一列就是表頭 —— 匯出的 Excel 前面有標題和說明，
    表頭在第 4 列。

    判斷逐列式時要先確定這一列**沒有一整排日期**：主管的範本把「日期」
    這個字寫在姓名欄上面（編號 | 日期 | 7/6 | 7/7 …），只看關鍵字會把
    整張網格誤判成逐列式，然後把「編號」那一欄當成員工、「日期」那一欄
    當成日期，一筆都匯不進來。
    """
    blocks = _find_blocks(rows)
    if blocks:
        return blocks[0], False

    for i, row in enumerate(rows[:12]):
        texts = [_cell_text(c) for c in row]
        if any("日期" in t for t in texts) and \
                any(("員工" in t or "編號" in t or "姓名" in t) for t in texts):
            return i, True
    return None, False


def _day_from_header(v, period: PayPeriod) -> dt.date | None:
    """表頭那一格 → 日期。吃得下 1、01、7/2、2026-07-02、datetime。"""
    if v is None:
        return None
    if isinstance(v, dt.datetime):
        v = v.date()
    if isinstance(v, dt.date):
        # 只比對月和日，年份一律用這個期間的。Excel 會把手打的「1/5」自動存成
        # 日期格，年份則是打字當下那一年 —— 做 2026 年 1 月的班表，存進檔案裡
        # 是 2025-01-05。以前這裡連年份一起比，整塊表頭就被當成別的月份靜靜
        # 丟掉；但同一格如果留成純文字「1/5」反而收得進來，同一件事兩種結果。
        # 下面的文字分支本來就只看月份，這裡跟著一致。
        if v.month != period.month:
            return None
        try:
            return dt.date(period.year, period.month, v.day)
        except ValueError:          # 2/29 碰到平年
            return None

    text = str(v).strip()
    if not text:
        return None
    # 表頭常常會補一句話：「8月13日(14:30萬安演習)」。日期照抓，備註丟掉 ——
    # 以前整格認不得，那一天全店的班就都不會進來。
    note = re.match(r"[^(（]*", text).group(0).strip()
    text = note or text

    m = re.fullmatch(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text)
    if m:
        # 年份同上不當篩選條件，只看月份 —— 寫成「2025-01-05」的文字和存成
        # 日期格的 2025-01-05 得到同一個結果。
        _y, mo, d = (int(x) for x in m.groups())
        if mo != period.month:
            return None
        text = str(d)
    m = re.fullmatch(r"(\d{1,2})\s*[/月-]\s*(\d{1,2})\s*日?", text)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        if mo != period.month:
            return None
        text = str(d)
    m = re.fullmatch(r"0*(\d{1,2})\s*[日]?", text)
    if m:
        d = int(m.group(1))
        try:
            return dt.date(period.year, period.month, d)
        except ValueError:
            return None
    return None


def import_shifts(session: Session, period: PayPeriod, content: bytes,
                  filename: str = "") -> ImportResult:
    """匯入排班 Excel／CSV。自動判斷是「網格式」還是「逐列式」。

    網格式（和畫面上的排班表、匯出的檔案一樣）：
        員工編號 | 姓名 | 1 | 2 | 3 | …
        20240802 | 王小明 | 早班 | 休 | 10:00-18:30 | …

    逐列式：
        員工編號 | 日期 | 上班 | 下班
        20240802 | 2026-07-02 | 10:00 | 18:30
    """
    res = ImportResult()
    rows = _rows_from_bytes(content, filename)
    rows = [r for r in rows if any(_cell_text(c) for c in r)]
    if not rows:
        raise ValueError("檔案是空的")

    ensure_defaults(session)
    tpl_by_name = {t.name: t for t in templates(session)}
    people = list(session.scalars(select(Employee)).all())
    by_code = {e.code.strip(): e for e in people if e.code}
    by_name = {e.name.strip(): e for e in people if e.name}
    # 班表上寫的是平常叫的稱呼（阿明哥、Alex、小芳），不是名冊上的全名
    by_nick = {e.nickname.strip(): e for e in people if e.nickname}

    def find_emp(*values):
        for v in values:
            key = _cell_text(v)
            if not key:
                continue
            # Excel 常把純數字員工編號存成 20240802.0
            key = re.sub(r"\.0$", "", key)
            hit = by_code.get(key) or by_name.get(key) or by_nick.get(key)
            if hit:
                return hit
        return None

    header_i, long_form = _find_header(rows)
    if header_i is None:
        raise ValueError(
            "看不出這是排班表。請用『員工編號 + 每天一欄』的格式，"
            "或先按「下載目前排班（Excel）」拿到範本再填。")
    header = rows[header_i]
    body = rows[header_i + 1:]
    header_days = {i: d for i, c in enumerate(header)
                   if (d := _day_from_header(c, period)) is not None}

    cells: dict[tuple[int, dt.date], tuple[dt.time, dt.time] | None] = {}
    seen_emp: set[int] = set()

    if long_form:
        idx = {}
        for i, c in enumerate(header):
            t = _cell_text(c)
            for key, names in (("emp", ("員工編號", "編號", "員工", "姓名")),
                               ("date", ("日期", "排班日期", "上班日期")),
                               ("start", ("上班", "上班時間", "開始")),
                               ("end", ("下班", "下班時間", "結束")),
                               ("shift", ("班別", "班次"))):
                if key not in idx and any(n in t for n in names):
                    idx[key] = i
        if "date" not in idx or "emp" not in idx:
            raise ValueError("逐列式需要「員工編號」與「日期」兩欄")

        for n, row in enumerate(body, start=header_i + 2):
            emp = find_emp(row[idx["emp"]] if idx["emp"] < len(row) else None)
            if emp is None:
                res.unknown.add(_cell_text(row[idx["emp"]] if idx["emp"] < len(row) else ""))
                continue
            day = _day_from_header(row[idx["date"]] if idx["date"] < len(row) else None,
                                   period)
            if day is None:
                res.problems.append(f"第 {n} 列：日期不在 {period.label} 或無法解析")
                continue
            if "start" in idx and "end" in idx:
                text = (f"{_cell_text(row[idx['start']] if idx['start'] < len(row) else '')}"
                        f"-{_cell_text(row[idx['end']] if idx['end'] < len(row) else '')}")
            else:
                text = _cell_text(row[idx.get("shift", 0)] if idx.get("shift") is not None
                                  and idx["shift"] < len(row) else "")
            segs = parse_cell(text, tpl_by_name)
            cells[(emp.id, day)] = segs
            seen_emp.add(emp.id)
            res.days.add(day)
            res.cells += 1
            res.split_cells += len(segs) > 1
    else:
        # 一週一塊、上下堆疊的班表：每一塊各自有日期表頭，要逐塊處理。
        blocks = _find_blocks(rows)
        bounds = blocks + [len(rows)]
        any_day = False
        for bi, start in enumerate(blocks):
            head = rows[start]
            day_cols = {i: d for i, c in enumerate(head)
                        if (d := _day_from_header(c, period)) is not None}
            if day_cols:
                any_day = True
                res.days.update(day_cols.values())
            elif _day_columns(head) >= 2:
                continue        # 整塊都是別的月份（例如跨到下個月的那幾天）

            for row in rows[start + 1:bounds[bi + 1]]:
                emp = find_emp(*row[:3])
                if emp is None:
                    # 星期那一列（一二三四五六日）前兩欄是空的，靜靜跳過就好；
                    # 真的有名字卻對不到人才回報
                    label = " ".join(_cell_text(c) for c in row[:2]).strip()
                    if label and not _is_weekday_row(row):
                        res.unknown.add(label)
                    continue
                seen_emp.add(emp.id)
                for i, day in day_cols.items():
                    if i >= len(row):
                        continue
                    segs = parse_cell(_cell_text(row[i]), tpl_by_name)
                    cells[(emp.id, day)] = segs
                    res.cells += 1
                    res.split_cells += len(segs) > 1

        if not any_day:
            raise ValueError(
                f"表頭裡沒有任何屬於 {period.label} 的日期欄位。"
                f"日期只比對月份（年份會自動用 {period.year}），"
                f"所以請確認 Excel 上的**月份**是 {period.month} 月")

    res.matched_employees = len(seen_emp)
    res.save = save_grid(session, period, cells, source="匯入")
    return res


# ═══════════════════════════════════════════════════════════════════
#  匯出
# ═══════════════════════════════════════════════════════════════════

def cell_text(shift: WorkShift,
              tpl_label: dict[tuple[dt.time, dt.time], str] | None = None) -> str:
    """一筆排班 → 格子裡的文字。兩頭班寫成「10:00-13:30 17:00-22:30」。

    匯出、畫面上的網格都用這個，所以下載下來的檔案改一改再傳回來，
    兩段班不會在來回之間被吃掉。
    """
    first = f"{shift.start_time:%H:%M}-{shift.end_time:%H:%M}"
    if shift.start_time2 and shift.end_time2:
        # 兩頭班一律寫時間，不用班別名稱 —— 「早班 17:00-22:30」再讀回來
        # 會被當成只有 17:00-22:30 一段，第一段就這樣被吃掉了
        return f"{first} {shift.start_time2:%H:%M}-{shift.end_time2:%H:%M}"
    return (tpl_label or {}).get((shift.start_time, shift.end_time)) or first


def shift_hours(shift: WorkShift) -> float:
    """排班時數（兩段各自算，中間離店的那幾小時不算）。"""
    from .attendance import minutes_between
    total = minutes_between(shift.start_time, shift.end_time)
    if shift.start_time2 and shift.end_time2:
        total += minutes_between(shift.start_time2, shift.end_time2)
    return total / 60


def export_book(session: Session, period: PayPeriod, people: list[Employee]) -> bytes:
    """匯出成網格式 Excel，改完可以直接再匯入回來。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "排班表"
    days = days_of(period)
    grid = load_grid(session, period)
    tpl_label = {(t.start_time, t.end_time): t.name for t in templates(session)}

    ws.cell(1, 1, f"{period.label} 排班表").font = Font(bold=True, size=14)
    ws.cell(2, 1, "格子可以填班別名稱（早班）或時間（10:00-18:30），休假留空或填「休」。"
                  "改完存檔後，回排班表頁面上傳這個檔案即可。")

    head = PatternFill("solid", fgColor="1F3A5F")
    weekend = PatternFill("solid", fgColor="F2F4F8")
    white = Font(color="FFFFFF", bold=True)
    for c, title in enumerate(["員工編號", "姓名"], start=1):
        cell = ws.cell(4, c, title)
        cell.fill, cell.font = head, white
    for i, day in enumerate(days):
        cell = ws.cell(4, 3 + i, day.day)
        cell.fill, cell.font = head, white
        cell.alignment = Alignment(horizontal="center")
        w = ws.cell(5, 3 + i, "一二三四五六日"[day.weekday()])
        w.alignment = Alignment(horizontal="center")
        if day.weekday() >= 5:
            w.fill = weekend

    for r, e in enumerate(people, start=6):
        ws.cell(r, 1, e.code)
        ws.cell(r, 2, e.name)
        for i, day in enumerate(days):
            s = grid.get((e.id, day))
            if s is None:
                continue
            text = cell_text(s, tpl_label)
            cell = ws.cell(r, 3 + i, text)
            cell.alignment = Alignment(horizontal="center")

    ws.column_dimensions["A"].width = 12
    ws.column_dimensions["B"].width = 11
    for i, day in enumerate(days):
        # 兩頭班那一格是「10:00-13:30 17:00-22:30」，11 個字寬放不下
        wide = any((s2 := grid.get((e.id, day))) is not None and s2.start_time2
                   for e in people)
        ws.column_dimensions[get_column_letter(3 + i)].width = 24 if wide else 11
    ws.freeze_panes = "C6"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
