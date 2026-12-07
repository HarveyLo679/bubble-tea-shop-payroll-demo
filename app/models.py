# -*- coding: utf-8 -*-
"""資料表定義。所有跨表關聯一律用 employee_id（不再用姓名 VLOOKUP）。"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    Boolean, Date, DateTime, Float, ForeignKey, Integer, Numeric, String, Text,
    UniqueConstraint, Index,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


Money = Numeric(12, 2)


# ═══════════════════════════════════════════════════════════════════
#  設定 / 參數
# ═══════════════════════════════════════════════════════════════════

class Company(Base):
    """公司抬頭。薪資單、轉帳表會用到。"""
    __tablename__ = "company"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), default="示範商行")
    store_name: Mapped[str] = mapped_column(String(120), default="示範茶飲#示範一號店")
    tax_id: Mapped[Optional[str]] = mapped_column(String(20))
    insurance_unit_no: Mapped[Optional[str]] = mapped_column(String(40))


class RateSet(Base):
    """每年一組費率。換年度只要新增一列，不用改任何公式。"""
    __tablename__ = "rate_set"
    id: Mapped[int] = mapped_column(primary_key=True)
    year: Mapped[int] = mapped_column(Integer, unique=True, index=True)  # 民國年，例 115
    effective_from: Mapped[dt.date] = mapped_column(Date)

    # 勞保
    labor_ordinary_rate: Mapped[float] = mapped_column(Float, default=0.115)   # 普通事故
    employment_rate: Mapped[float] = mapped_column(Float, default=0.01)        # 就業保險
    labor_employee_share: Mapped[float] = mapped_column(Float, default=0.20)
    labor_employer_share: Mapped[float] = mapped_column(Float, default=0.70)
    labor_gov_share: Mapped[float] = mapped_column(Float, default=0.10)
    # 職災保險（行業別費率，飲料店適用 0.19%）
    occupational_rate: Mapped[float] = mapped_column(Float, default=0.0019)
    # 積欠工資墊償基金
    wage_arrears_rate: Mapped[float] = mapped_column(Float, default=0.00025)

    # 健保
    health_rate: Mapped[float] = mapped_column(Float, default=0.0517)
    health_employee_share: Mapped[float] = mapped_column(Float, default=0.30)
    health_employer_share: Mapped[float] = mapped_column(Float, default=0.60)
    health_gov_share: Mapped[float] = mapped_column(Float, default=0.10)
    health_avg_dependants: Mapped[float] = mapped_column(Float, default=1.56)
    health_max_billed_dependants: Mapped[int] = mapped_column(Integer, default=3)

    # 勞退
    pension_employer_rate: Mapped[float] = mapped_column(Float, default=0.06)

    # 二代健保補充保費
    supplement_rate: Mapped[float] = mapped_column(Float, default=0.0211)
    supplement_threshold_multiple: Mapped[float] = mapped_column(Float, default=4.0)

    # 免稅加班：每月時數上限（所得稅法 §14 / 勞基法 §32）
    tax_free_ot_hours: Mapped[float] = mapped_column(Float, default=46.0)

    note: Mapped[Optional[str]] = mapped_column(Text)
    brackets: Mapped[list["Bracket"]] = relationship(back_populates="rate_set",
                                                     cascade="all, delete-orphan")


class Bracket(Base):
    """四張級距表共用一張表：勞保 / 職保 / 健保 / 勞退。
    查表一律用 min_salary <= 約定薪資 的最後一筆（等同 VLOOKUP(...,TRUE)）。"""
    __tablename__ = "bracket"
    id: Mapped[int] = mapped_column(primary_key=True)
    rate_set_id: Mapped[int] = mapped_column(ForeignKey("rate_set.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(20), index=True)  # labor/occupational/health/pension
    grade: Mapped[Optional[str]] = mapped_column(String(30))
    min_salary: Mapped[int] = mapped_column(Integer)
    max_salary: Mapped[Optional[int]] = mapped_column(Integer)
    amount: Mapped[int] = mapped_column(Integer)              # 月投保薪資 / 月提繳工資
    part_time: Mapped[bool] = mapped_column(Boolean, default=False)

    rate_set: Mapped[RateSet] = relationship(back_populates="brackets")
    __table_args__ = (Index("ix_bracket_lookup", "rate_set_id", "kind", "min_salary"),)


class SalaryBase(Base):
    """薪資基礎：底薪級別、津貼、主管加給。取代『薪資基礎』工作表。"""
    __tablename__ = "salary_base"
    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(String(30))   # pay_grade / allowance / supervisor / deduction
    key: Mapped[str] = mapped_column(String(60))        # 新進 / 會做飲料 / 全勤津貼 / 店長 …
    monthly: Mapped[Decimal] = mapped_column(Money, default=0)
    hourly: Mapped[Decimal] = mapped_column(Money, default=0)
    note: Mapped[Optional[str]] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("category", "key"),)


class BonusRule(Base):
    """獎金級距：店長獎金% / 達標獎金額 / 零差評獎金%（依營業額）。

    同一個 kind 可以有好幾套級距，用 effective_ym（生效年月，例如 202609）
    分版本 —— 查表時取「生效年月 ≦ 該期間」裡最新的那一套。

    規則改版時**不能直接改數字**：級距表是全域的，改下去連已經結算過的
    月份重新試算都會跟著變，7 月發出去的薪水在帳上會變成另一個數字。
    所以新規則是新增一套、標上生效年月，舊月份繼續查到舊的那一套。
    """
    __tablename__ = "bonus_rule"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)  # manager/target/zero_review
    effective_ym: Mapped[int] = mapped_column(Integer, default=0, index=True)
    min_revenue: Mapped[int] = mapped_column(Integer)
    max_revenue: Mapped[int] = mapped_column(Integer)
    pct: Mapped[Optional[float]] = mapped_column(Float)
    amount: Mapped[Optional[int]] = mapped_column(Integer)


class BonusSetting(Base):
    """零差評獎金分配比例等單值設定。"""
    __tablename__ = "bonus_setting"
    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(60), unique=True)
    value: Mapped[float] = mapped_column(Float)
    note: Mapped[Optional[str]] = mapped_column(Text)


class LeaveType(Base):
    """法定假別。"""
    __tablename__ = "leave_type"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), unique=True)   # 特休假 / 病假A …
    name: Mapped[str] = mapped_column(String(60))
    law: Mapped[Optional[str]] = mapped_column(String(60))
    rule: Mapped[Optional[str]] = mapped_column(Text)
    days_full: Mapped[Optional[float]] = mapped_column(Float)
    days_part: Mapped[Optional[str]] = mapped_column(Text)
    unit_hours: Mapped[Optional[float]] = mapped_column(Float)
    keeps_attendance_bonus: Mapped[bool] = mapped_column(Boolean, default=True)  # 全勤有無
    pay_ratio: Mapped[float] = mapped_column(Float, default=1.0)   # 全薪1 / 半薪0.5 / 無薪0
    pay_label: Mapped[Optional[str]] = mapped_column(String(30))
    document: Mapped[Optional[str]] = mapped_column(Text)
    note: Mapped[Optional[str]] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


# ═══════════════════════════════════════════════════════════════════
#  員工
# ═══════════════════════════════════════════════════════════════════

class Employee(Base):
    """勞工名卡。依勞基法 §7，離職後仍需保存五年 → 只做停用不刪除。"""
    __tablename__ = "employee"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), unique=True, index=True)  # 員工編號，POS 對應鍵
    name: Mapped[str] = mapped_column(String(60), index=True)
    # 班表上寫的稱呼（阿明哥、Alex、小芳…）。排班表是店裡自己排的，寫的是
    # 平常叫的名字不是名冊上的全名，匯入時對不到人整個月的班就都進不來。
    nickname: Mapped[Optional[str]] = mapped_column(String(30), index=True)

    employment_type: Mapped[str] = mapped_column(String(10), default="計時")  # 正職 / 計時
    title: Mapped[Optional[str]] = mapped_column(String(30))                  # 店長/儲備幹部/雇主
    hired_on: Mapped[Optional[dt.date]] = mapped_column(Date)
    resigned_on: Mapped[Optional[dt.date]] = mapped_column(Date)
    converted_fulltime_on: Mapped[Optional[dt.date]] = mapped_column(Date)

    # 個資
    national_id: Mapped[Optional[str]] = mapped_column(String(20))
    birth_date: Mapped[Optional[dt.date]] = mapped_column(Date)
    gender: Mapped[Optional[str]] = mapped_column(String(4))
    education: Mapped[Optional[str]] = mapped_column(String(30))
    domicile: Mapped[Optional[str]] = mapped_column(String(60))
    address: Mapped[Optional[str]] = mapped_column(Text)
    phone: Mapped[Optional[str]] = mapped_column(String(30))
    emergency_contact: Mapped[Optional[str]] = mapped_column(Text)
    bank_account: Mapped[Optional[str]] = mapped_column(String(40))

    # 薪資基礎
    base_monthly: Mapped[Decimal] = mapped_column(Money, default=0)      # A.底薪(正職)
    hourly_rate: Mapped[Decimal] = mapped_column(Money, default=0)       # B.時薪(計時)
    hours_per_day: Mapped[float] = mapped_column(Float, default=0)
    days_per_week: Mapped[float] = mapped_column(Float, default=0)
    attendance_allowance: Mapped[Decimal] = mapped_column(Money, default=0)  # C.全勤津貼
    overtime_allowance: Mapped[Decimal] = mapped_column(Money, default=0)    # D.加班津貼
    supervisor_allowance: Mapped[Decimal] = mapped_column(Money, default=0)  # E.主管加給
    # F.輪班津貼（2026-09 正職新制，每月固定 1,000）。固定給與，要計入
    # 約定薪資 —— 它會影響勞保／職保／健保／勞退四張級距表的查表基準。
    shift_allowance: Mapped[Decimal] = mapped_column(Money, default=0)

    # 勞保 / 職保
    # 勞保與職保的分級表最低級距不同（部分工時勞保可到 11,100，職保最低 29,500），
    # 所以手動指定必須各有各的欄位，不能共用。
    labor_insured: Mapped[bool] = mapped_column(Boolean, default=True)
    employment_insured: Mapped[bool] = mapped_column(Boolean, default=True)  # 就業保險：雇主/合夥人/65歲以上為否
    occupational_insured: Mapped[bool] = mapped_column(Boolean, default=True)
    insured_on: Mapped[Optional[dt.date]] = mapped_column(Date)     # 加保日
    uninsured_on: Mapped[Optional[dt.date]] = mapped_column(Date)   # 退保日（最後在保日）
    labor_salary_override: Mapped[Optional[int]] = mapped_column(Integer)
    occupational_salary_override: Mapped[Optional[int]] = mapped_column(Integer)
    # 職保與勞保各自獨立（勞工職業災害保險及保護法自 111/5/1 施行）：
    # 職保沒有年齡上限，滿 65 歲已領老年給付、不能再保勞保的人仍然強制納保，
    # 所以加退保日不能共用勞保的欄位。留空時才沿用勞保日期／在職日期。
    occupational_insured_on: Mapped[Optional[dt.date]] = mapped_column(Date)
    occupational_uninsured_on: Mapped[Optional[dt.date]] = mapped_column(Date)

    # 健保
    health_role: Mapped[str] = mapped_column(String(10), default="B.員工")  # A.雇主/B.員工/C.眷屬/不投保
    health_insured_on: Mapped[Optional[dt.date]] = mapped_column(Date)
    health_uninsured_on: Mapped[Optional[dt.date]] = mapped_column(Date)
    health_salary_override: Mapped[Optional[int]] = mapped_column(Integer)
    # 滿 65 歲由地方政府補助保費者免自付額（例：桃園市）
    health_no_self_pay: Mapped[bool] = mapped_column(Boolean, default=False)
    health_no_self_pay_reason: Mapped[Optional[str]] = mapped_column(String(60))

    # 勞退 —— 與勞保各自獨立。沒有勞保的人（例如雇主本人）仍可自提勞退，
    # 所以提繳起訖日不共用勞保的加退保日。
    pension_enrolled: Mapped[bool] = mapped_column(Boolean, default=True)   # 雇主本人不得由公司提繳
    pension_self_rate: Mapped[float] = mapped_column(Float, default=0.0)    # 自提 0 ~ 0.06
    pension_salary_override: Mapped[Optional[int]] = mapped_column(Integer)
    pension_insured_on: Mapped[Optional[dt.date]] = mapped_column(Date)
    pension_uninsured_on: Mapped[Optional[dt.date]] = mapped_column(Date)

    # 計時人員通常以各項保險的最低級距投保，不隨當月時數浮動
    use_minimum_bracket: Mapped[bool] = mapped_column(Boolean, default=False)

    # 輕度身心障礙 —— 依《身心障礙者參加社會保險保險費補助辦法》§5，
    # 政府補助「被保險人自付部分」的 1/4（勞保、就保、健保）。
    # 公司負擔那一份完全不變；職保沒有自付額、勞退不是社會保險、
    # 二代健保補充保費明文排除，三者都不適用。
    # 縣市政府主動報送，勞保局／健保署直接在投保單位的繳款單裡扣掉。
    mild_disability: Mapped[bool] = mapped_column(Boolean, default=False)

    # 每分鐘計薪（老闆、主管這類不打休息卡的人）：
    # 打卡幾點幾分就從幾點幾分算，不取整、不算遲到早退；
    # 休息改成「在店滿 4.5 小時扣 30 分，一天最多 30 分」。
    # 加班、假日倍率、勞健保全部與一般人員相同。
    per_minute_pay: Mapped[bool] = mapped_column(Boolean, default=False)

    special_status: Mapped[Optional[str]] = mapped_column(String(60))  # 雇主/合夥人/身心障礙/退休再就業/65歲以上
    note: Mapped[Optional[str]] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)

    dependants: Mapped[list["Dependant"]] = relationship(
        back_populates="employee", cascade="all, delete-orphan")
    salary_changes: Mapped[list["SalaryChange"]] = relationship(
        back_populates="employee", cascade="all, delete-orphan",
        order_by="SalaryChange.effective_from.desc()")

    # ---- 衍生欄位（對應 Excel 的 P/Q/R/S 欄公式）----
    @property
    def is_fulltime(self) -> bool:
        return self.employment_type == "正職"

    def agreed_salary_at(self, year: int, month: int) -> Decimal:
        """**某個月份**的約定薪資。查保險級距、算加班費請假扣薪都要用這個。

        輪班津貼是 2026-09 才有的津貼，但它存在員工資料上、沒有時間概念：
        主管在 9 月把 1,000 填進去，8 月只要重新試算就會跟著多 1,000，
        投保級距也跟著跳一級 —— 已經發出去、申報過的月份在帳上變成另一
        個數字。所以生效年月之前的月份要把它扣掉。
        """
        total = self.agreed_salary
        if year * 100 + month < SHIFT_ALLOWANCE_FROM_YM:
            total -= Decimal(self.shift_allowance or 0)
        return total

    def daily_wage_at(self, year: int, month: int) -> Decimal:
        """某個月份的日薪（不含全勤津貼）。計時人員為 0。"""
        if not self.is_fulltime:
            return Decimal(0)
        return (self.agreed_salary_at(year, month)
                - Decimal(self.attendance_allowance or 0)) / 30

    def effective_hourly_at(self, year: int, month: int) -> Decimal:
        """某個月份的時薪（加班費、請假扣薪、遲到扣薪用）。"""
        if self.is_fulltime:
            return self.daily_wage_at(year, month) / 8
        return Decimal(self.hourly_rate or 0)

    @property
    def agreed_salary(self) -> Decimal:
        """約定薪資合計 — 保險級距查表的基準。
        正職：底薪+全勤+加班+主管加給+輪班
        計時：時薪×每日時數×每周天數×4 + 全勤+加班+主管加給+輪班

        **只放固定給與**。像幹部評分獎金那種每月隨分數浮動的，不算進來
        （2026-09-17 使用者確認：那是變動薪資），否則分數低的月份等於高報。
        """
        extra = (self.attendance_allowance or 0) + (self.overtime_allowance or 0) \
                + (self.supervisor_allowance or 0) + (self.shift_allowance or 0)
        if self.is_fulltime:
            return Decimal(self.base_monthly or 0) + Decimal(extra)
        return (Decimal(self.hourly_rate or 0) * Decimal(str(self.hours_per_day or 0))
                * Decimal(str(self.days_per_week or 0)) * 4) + Decimal(extra)

    @property
    def daily_wage(self) -> Decimal:
        """日薪（不含全勤津貼）。計時人員為 0。"""
        if not self.is_fulltime:
            return Decimal(0)
        return (self.agreed_salary - Decimal(self.attendance_allowance or 0)) / 30

    @property
    def effective_hourly(self) -> Decimal:
        """加班費、請假扣薪用的時薪。"""
        if self.is_fulltime:
            return self.daily_wage / 8
        return Decimal(self.hourly_rate or 0)

    @property
    def billable_dependants(self) -> int:
        return sum(1 for d in self.dependants if d.is_active_now())


# 2026-09 正職新制的生效年月。這兩項在生效之前的月份完全不計，
# 重新試算 8 月以前不會多出金額、也不會讓投保級距跳級。
SHIFT_ALLOWANCE_FROM_YM = 202609      # 輪班津貼
SCORE_BONUS_FROM_YM = 202609          # 幹部評分獎金


class Dependant(Base):
    """眷屬健保。健保費依附在員工身上，第 4 位（含）以上免收。"""
    __tablename__ = "dependant"
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(60))
    national_id: Mapped[Optional[str]] = mapped_column(String(20))
    relation: Mapped[Optional[str]] = mapped_column(String(20))  # 配偶/子女/父母
    birth_date: Mapped[Optional[dt.date]] = mapped_column(Date)
    insured_on: Mapped[Optional[dt.date]] = mapped_column(Date)
    uninsured_on: Mapped[Optional[dt.date]] = mapped_column(Date)
    note: Mapped[Optional[str]] = mapped_column(Text)
    employee: Mapped[Employee] = relationship(back_populates="dependants")

    def is_active_now(self, on: dt.date | None = None) -> bool:
        on = on or dt.date.today()
        if self.insured_on and self.insured_on > on:
            return False
        if self.uninsured_on and self.uninsured_on < on:
            return False
        return True


class SalaryChange(Base):
    """薪資異動歷程。Excel 只能寫在備註欄，這裡變成可查詢的紀錄。"""
    __tablename__ = "salary_change"
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id", ondelete="CASCADE"))
    effective_from: Mapped[dt.date] = mapped_column(Date)
    field: Mapped[str] = mapped_column(String(40))     # hourly_rate / base_monthly / 投保薪資 …
    old_value: Mapped[Optional[str]] = mapped_column(String(60))
    new_value: Mapped[Optional[str]] = mapped_column(String(60))
    note: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    employee: Mapped[Employee] = relationship(back_populates="salary_changes")


# ═══════════════════════════════════════════════════════════════════
#  薪資期間 / 出勤 / 請假
# ═══════════════════════════════════════════════════════════════════

class PayPeriod(Base):
    """一個月一筆。所有月結資料都掛在它底下。"""
    __tablename__ = "pay_period"
    id: Mapped[int] = mapped_column(primary_key=True)
    year: Mapped[int] = mapped_column(Integer)     # 西元年
    month: Mapped[int] = mapped_column(Integer)
    revenue: Mapped[Decimal] = mapped_column(Money, default=0)       # 當月營業額
    bad_reviews: Mapped[int] = mapped_column(Integer, default=0)     # 差評數
    target_divisor: Mapped[int] = mapped_column(Integer, default=1)  # 達標獎金除數
    rate_set_id: Mapped[Optional[int]] = mapped_column(ForeignKey("rate_set.id"))
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    __table_args__ = (UniqueConstraint("year", "month"),)

    @property
    def label(self) -> str:
        return f"{self.year}年{self.month:02d}月"

    @property
    def first_day(self) -> dt.date:
        return dt.date(self.year, self.month, 1)


class Holiday(Base):
    """假日認定。決定加班費倍率。"""
    __tablename__ = "holiday"
    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date, unique=True, index=True)
    day_type: Mapped[str] = mapped_column(String(20))  # 平日/休息日/例假日/國定假日/颱風假/店休
    name: Mapped[Optional[str]] = mapped_column(String(60))
    note: Mapped[Optional[str]] = mapped_column(Text)


class WorkShift(Base):
    """排班表：這位員工這天「應該」幾點上班、幾點下班。

    有了排班才能判斷遲到與加班：
      · 提早打卡不算工時（10 點的班 9:50 打卡，一律從 10:00 起算）
      · 晚於班表開始 → 記錄遲到分鐘
      · 超過班表結束的時數 → 加班

    來源可以是人工輸入，或未來排班系統的截圖辨識／匯入。
    """
    __tablename__ = "work_shift"
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id", ondelete="CASCADE"),
                                             index=True)
    work_date: Mapped[dt.date] = mapped_column(Date, index=True)
    start_time: Mapped[dt.time]
    end_time: Mapped[dt.time]
    # 兩頭班（2 段班）的第二段：10:00-13:30 下班、17:00-22:30 再上班。
    # 店裡的班表就是把兩段寫在同一格裡，一天只存一組時間會漏掉後面那段。
    start_time2: Mapped[Optional[dt.time]]
    end_time2: Mapped[Optional[dt.time]]
    source: Mapped[str] = mapped_column(String(10), default="人工")  # 人工/匯入/截圖
    note: Mapped[Optional[str]] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("employee_id", "work_date"),)


class ShiftTemplate(Base):
    """班別範本：早班 10:00-18:30 這種固定時段。

    排班表用這些範本當調色盤 —— 選一個班別再點格子就排好，
    不用每一格都重打時間。店裡的班型是固定的幾種，改這裡就好。
    """
    __tablename__ = "shift_template"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(20), unique=True)   # 早班 / 中班 / 晚班
    start_time: Mapped[dt.time]
    end_time: Mapped[dt.time]
    sort: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    @property
    def label(self) -> str:
        return f"{self.start_time:%H:%M}–{self.end_time:%H:%M}"

    @property
    def hours(self) -> float:
        s = self.start_time.hour * 60 + self.start_time.minute
        e = self.end_time.hour * 60 + self.end_time.minute
        if e < s:
            e += 24 * 60
        return round((e - s) / 60, 2)


class Policy(Base):
    """公司政策參數（非法定費率，所以不放在 RateSet）。

    例：遲到寬限分鐘、班表取整分鐘、里程單價。
    """
    __tablename__ = "policy"
    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(60), unique=True)
    value: Mapped[float] = mapped_column(Float)
    label: Mapped[str] = mapped_column(String(60))
    note: Mapped[Optional[str]] = mapped_column(Text)


class PunchRecord(Base):
    """POS 打卡原始紀錄。匯入後不修改，修正一律寫在 AttendanceDay。"""
    __tablename__ = "punch_record"
    id: Mapped[int] = mapped_column(primary_key=True)
    period_id: Mapped[int] = mapped_column(ForeignKey("pay_period.id", ondelete="CASCADE"), index=True)
    employee_id: Mapped[Optional[int]] = mapped_column(ForeignKey("employee.id"))
    employee_code: Mapped[str] = mapped_column(String(30), index=True)
    employee_name: Mapped[Optional[str]] = mapped_column(String(60))
    work_date: Mapped[dt.date] = mapped_column(Date, index=True)
    punch_in: Mapped[Optional[dt.time]]
    punch_out: Mapped[Optional[dt.time]]
    location: Mapped[Optional[str]] = mapped_column(String(120))
    raw_hours: Mapped[Optional[str]] = mapped_column(String(40))
    status: Mapped[Optional[str]] = mapped_column(String(20))   # 修改 / 空白
    problem: Mapped[Optional[str]] = mapped_column(String(120)) # 未打下班卡 / 查無此員工 …
    __table_args__ = (Index("ix_punch_emp_date", "period_id", "employee_code", "work_date"),)


class AttendanceDay(Base):
    """一人一天一筆的出勤核算結果（對應『出勤.加班核算表』）。"""
    __tablename__ = "attendance_day"
    id: Mapped[int] = mapped_column(primary_key=True)
    period_id: Mapped[int] = mapped_column(ForeignKey("pay_period.id", ondelete="CASCADE"), index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id"), index=True)
    work_date: Mapped[dt.date] = mapped_column(Date, index=True)
    day_type: Mapped[str] = mapped_column(String(20), default="平日")

    punch_in: Mapped[Optional[dt.time]]      # 實際刷卡
    punch_out: Mapped[Optional[dt.time]]
    shift_in: Mapped[Optional[dt.time]]      # 排定班表（來自排班表或人工填寫）
    shift_out: Mapped[Optional[dt.time]]
    # 兩頭班（2 段班）的第二段。中間離店那幾個小時本來就不在店裡，
    # 所以兩段各自算時數、各自算休息，不能併成一段連續的班去推算。
    punch_in2: Mapped[Optional[dt.time]]
    punch_out2: Mapped[Optional[dt.time]]
    shift_in2: Mapped[Optional[dt.time]]
    shift_out2: Mapped[Optional[dt.time]]
    shift_source: Mapped[Optional[str]] = mapped_column(String(10))  # 排班表/人工/推定
    # 取整後真正用來計薪的時間：提早打卡不算，遲到才從實際打卡起算
    effective_in: Mapped[Optional[dt.time]]
    effective_out: Mapped[Optional[dt.time]]
    late_minutes: Mapped[int] = mapped_column(Integer, default=0)         # 上班遲到分鐘
    early_leave_minutes: Mapped[int] = mapped_column(Integer, default=0)  # 早退分鐘
    break_minutes: Mapped[int] = mapped_column(Integer, default=0)   # 休息（不計薪）分鐘
    # 休息超過 30 分鐘的部分，與上班遲到一起累計到每月門檻
    break_late_minutes: Mapped[int] = mapped_column(Integer, default=0)
    # 主管在出勤表上自己改過休息分鐘 → 之後重算不再覆蓋。
    # 沒改過的（含只改了備註的手改列）仍會依在店時間重新換算。
    break_manual: Mapped[bool] = mapped_column(Boolean, default=False)
    # 主管手動加給的分鐘數（以分鐘計，不受下班無條件捨去影響）：
    # 例如 22:30 該收店卻收到 22:45，主管填 15 就多給 15 分鐘的薪水。
    extra_minutes: Mapped[int] = mapped_column(Integer, default=0)

    actual_hours: Mapped[float] = mapped_column(Float, default=0)    # 實際上班時數
    normal_hours: Mapped[float] = mapped_column(Float, default=0)    # 正常班時數
    ot_hours: Mapped[float] = mapped_column(Float, default=0)        # 加班時數
    ot_pay: Mapped[Decimal] = mapped_column(Money, default=0)        # 當日加班費合計
    ot_pay_holiday: Mapped[Decimal] = mapped_column(Money, default=0)  # 國定假日 8 小時內（免稅）
    ot_detail: Mapped[Optional[str]] = mapped_column(Text)           # JSON：各段時數×倍率
    manual: Mapped[bool] = mapped_column(Boolean, default=False)     # 主管手改過就不被重算覆蓋
    # 打卡不完整或排班沒出勤時的標記：忘打卡 / 未打卡 / 排班未出勤
    attendance_flag: Mapped[Optional[str]] = mapped_column(String(20))
    # 當天是連續出勤的第幾天（跨月、跨年都接續算）。
    # 純資訊：四週變形工時下連上第 6、7 天就是普通工作日，不影響日別與薪資
    consecutive_day: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[Optional[str]] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("period_id", "employee_id", "work_date"),)


class LeaveRecord(Base):
    """請假紀錄（對應『請假統計表』）。"""
    __tablename__ = "leave_record"
    id: Mapped[int] = mapped_column(primary_key=True)
    period_id: Mapped[int] = mapped_column(ForeignKey("pay_period.id", ondelete="CASCADE"), index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id"), index=True)
    leave_type_id: Mapped[int] = mapped_column(ForeignKey("leave_type.id"))
    leave_date: Mapped[dt.date] = mapped_column(Date)
    start_time: Mapped[Optional[dt.time]]
    end_time: Mapped[Optional[dt.time]]
    break_minutes: Mapped[int] = mapped_column(Integer, default=0)
    minutes: Mapped[int] = mapped_column(Integer, default=0)
    full_day: Mapped[bool] = mapped_column(Boolean, default=False)
    keeps_attendance_bonus: Mapped[bool] = mapped_column(Boolean, default=True)  # 可覆寫假別預設
    pay_ratio: Mapped[float] = mapped_column(Float, default=1.0)
    deduction: Mapped[Decimal] = mapped_column(Money, default=0)   # 負數
    note: Mapped[Optional[str]] = mapped_column(Text)

    leave_type: Mapped[LeaveType] = relationship()


class AnnualLeave(Base):
    """特休管理。依勞基法 §38 年資給假。"""
    __tablename__ = "annual_leave"
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id", ondelete="CASCADE"), index=True)
    period_start: Mapped[dt.date] = mapped_column(Date)   # 特休年度起
    period_end: Mapped[dt.date] = mapped_column(Date)     # 特休到期日
    seniority_label: Mapped[str] = mapped_column(String(30))   # 滿半年 / 滿1年 …
    days: Mapped[float] = mapped_column(Float, default=0)
    hours: Mapped[float] = mapped_column(Float, default=0)
    used_hours: Mapped[float] = mapped_column(Float, default=0)
    cashed_hours: Mapped[float] = mapped_column(Float, default=0)  # 未休折現
    cashed_amount: Mapped[Decimal] = mapped_column(Money, default=0)
    settle_period: Mapped[Optional[str]] = mapped_column(String(10))  # 結薪月份 YYYY-MM
    note: Mapped[Optional[str]] = mapped_column(Text)

    @property
    def balance_hours(self) -> float:
        return round(self.hours - self.used_hours - self.cashed_hours, 2)


class SupervisorScore(Base):
    """幹部評分（2026-09 正職新制）。主管每月幫每位正職打分。

    五個項目各有自己的上限，加起來滿分 100：

        貫徹公司文化 40   溝通協調 10   店舖環境 10
        教學步驟     30   顧客服務 10

    獎金 = 上限金額（預設 5,000）×（總分 ÷ 100）。80 分就是 4,000。

    **沒有評分紀錄 ≠ 0 分**：沒打分就是還沒評，薪資試算會出警告要主管去打；
    真的要給 0 分就建一筆、分數填 0。兩者混在一起的話，主管忘了打分會變成
    無聲地少發一筆獎金。
    """
    __tablename__ = "supervisor_score"
    id: Mapped[int] = mapped_column(primary_key=True)
    period_id: Mapped[int] = mapped_column(ForeignKey("pay_period.id", ondelete="CASCADE"), index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id", ondelete="CASCADE"), index=True)
    culture: Mapped[int] = mapped_column(Integer, default=0)      # 貫徹公司文化（上限 40）
    communication: Mapped[int] = mapped_column(Integer, default=0)  # 溝通協調（10）
    environment: Mapped[int] = mapped_column(Integer, default=0)  # 店舖環境（10）
    teaching: Mapped[int] = mapped_column(Integer, default=0)     # 教學步驟（30）
    service: Mapped[int] = mapped_column(Integer, default=0)      # 顧客服務（10）
    note: Mapped[Optional[str]] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("period_id", "employee_id"),)

    # (欄位, 顯示名稱, 上限)
    ITEMS = (("culture", "貫徹公司文化", 40),
             ("communication", "溝通協調", 10),
             ("environment", "店舖環境", 10),
             ("teaching", "教學步驟", 30),
             ("service", "顧客服務", 10))

    @property
    def total(self) -> int:
        return sum(min(getattr(self, f) or 0, cap) for f, _n, cap in self.ITEMS)


class Mileage(Base):
    """里程津貼：每公里 2 元。"""
    __tablename__ = "mileage"
    id: Mapped[int] = mapped_column(primary_key=True)
    period_id: Mapped[int] = mapped_column(ForeignKey("pay_period.id", ondelete="CASCADE"), index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id"), index=True)
    km: Mapped[float] = mapped_column(Float, default=0)
    rate: Mapped[Decimal] = mapped_column(Money, default=2)
    amount: Mapped[Decimal] = mapped_column(Money, default=0)
    note: Mapped[Optional[str]] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("period_id", "employee_id"),)


class Adjustment(Base):
    """手動加減項：其他津貼、其他代扣、已付現金、三節禮金、免稅特休未休、代扣所得稅…"""
    __tablename__ = "adjustment"
    id: Mapped[int] = mapped_column(primary_key=True)
    period_id: Mapped[int] = mapped_column(ForeignKey("pay_period.id", ondelete="CASCADE"), index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))   # 見 services/payroll.ADJUSTMENT_KINDS
    amount: Mapped[Decimal] = mapped_column(Money, default=0)
    note: Mapped[Optional[str]] = mapped_column(Text)


# ═══════════════════════════════════════════════════════════════════
#  月結結果
# ═══════════════════════════════════════════════════════════════════

class PayrollLine(Base):
    """薪資清冊每人一列。重算會整批覆蓋（期間鎖定後禁止）。"""
    __tablename__ = "payroll_line"
    id: Mapped[int] = mapped_column(primary_key=True)
    period_id: Mapped[int] = mapped_column(ForeignKey("pay_period.id", ondelete="CASCADE"), index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id"), index=True)

    employment_type: Mapped[str] = mapped_column(String(10))
    title: Mapped[Optional[str]] = mapped_column(String(30))
    worked_days: Mapped[int] = mapped_column(Integer, default=0)     # 本月在職天數（算到30）
    insured_days: Mapped[int] = mapped_column(Integer, default=0)    # 本月投保天數

    # 給付
    base_pay: Mapped[Decimal] = mapped_column(Money, default=0)          # 底薪(正職，依比例)
    hourly_pay: Mapped[Decimal] = mapped_column(Money, default=0)        # 底薪(計時，依時數)
    normal_hours: Mapped[float] = mapped_column(Float, default=0)
    attendance_allowance: Mapped[Decimal] = mapped_column(Money, default=0)
    overtime_allowance: Mapped[Decimal] = mapped_column(Money, default=0)
    supervisor_allowance: Mapped[Decimal] = mapped_column(Money, default=0)
    shift_allowance: Mapped[Decimal] = mapped_column(Money, default=0)   # 輪班津貼
    score_bonus: Mapped[Decimal] = mapped_column(Money, default=0)       # 幹部評分獎金
    manager_bonus: Mapped[Decimal] = mapped_column(Money, default=0)     # 店長/儲備幹部獎金
    target_bonus: Mapped[Decimal] = mapped_column(Money, default=0)      # 達標獎金
    zero_review_bonus: Mapped[Decimal] = mapped_column(Money, default=0) # 零差評獎金
    mileage: Mapped[Decimal] = mapped_column(Money, default=0)
    other_allowance: Mapped[Decimal] = mapped_column(Money, default=0)   # 應稅加班費＋其他
    leave_deduction_keep: Mapped[Decimal] = mapped_column(Money, default=0)  # 請假扣薪(有全勤)
    leave_deduction_lose: Mapped[Decimal] = mapped_column(Money, default=0)  # 請假扣薪(無全勤)
    late_minutes: Mapped[int] = mapped_column(Integer, default=0)            # 當月累計遲到分鐘
    late_paid_minutes: Mapped[int] = mapped_column(Integer, default=0)       # 扣除寬限後實扣分鐘
    late_deduction: Mapped[Decimal] = mapped_column(Money, default=0)        # 遲到扣薪（負數）
    ot_tax_free: Mapped[Decimal] = mapped_column(Money, default=0)       # 免稅加班費(平日)
    ot_tax_free_holiday: Mapped[Decimal] = mapped_column(Money, default=0)  # 免稅加班費(國定)
    ot_taxable: Mapped[Decimal] = mapped_column(Money, default=0)
    annual_leave_cash: Mapped[Decimal] = mapped_column(Money, default=0) # 免稅特休未休
    gross_fulltime: Mapped[Decimal] = mapped_column(Money, default=0)
    gross_parttime: Mapped[Decimal] = mapped_column(Money, default=0)

    # 代扣
    tax_withheld: Mapped[Decimal] = mapped_column(Money, default=0)
    labor_fee: Mapped[Decimal] = mapped_column(Money, default=0)         # 代扣勞保費（負）
    health_fee: Mapped[Decimal] = mapped_column(Money, default=0)        # 代扣健保費（負）
    # 輕度身心障礙政府補助的自付保費（勞保＋健保），正數；
    # 上面兩欄已經是扣掉補助後的實扣金額，這欄只是留紀錄好對繳款單。
    disability_subsidy: Mapped[Decimal] = mapped_column(Money, default=0)
    supplement_fee: Mapped[Decimal] = mapped_column(Money, default=0)
    pension_self: Mapped[Decimal] = mapped_column(Money, default=0)      # 代扣勞退自提（負）
    other_deduction: Mapped[Decimal] = mapped_column(Money, default=0)
    cash_paid: Mapped[Decimal] = mapped_column(Money, default=0)         # 已付現金（負）
    transfer_amount: Mapped[Decimal] = mapped_column(Money, default=0)   # 轉帳金額

    # 申報用
    taxable_salary: Mapped[Decimal] = mapped_column(Money, default=0)    # 應稅薪資
    supplement_base: Mapped[Decimal] = mapped_column(Money, default=0)   # 二代健保薪資
    supplement_estimate: Mapped[Decimal] = mapped_column(Money, default=0)

    # 公司負擔
    # 勞保與職保是兩張不同的保單（職保自 111/5/1 起獨立），投保薪資、
    # 投保天數、費率都不一樣，繳款單上也是分開列的，所以分兩欄存
    employer_labor: Mapped[Decimal] = mapped_column(Money, default=0)        # 勞保＋就保
    employer_occupational: Mapped[Decimal] = mapped_column(Money, default=0) # 職災保險
    employer_health: Mapped[Decimal] = mapped_column(Money, default=0)
    employer_pension: Mapped[Decimal] = mapped_column(Money, default=0)

    # 保險明細快照
    labor_salary: Mapped[int] = mapped_column(Integer, default=0)
    health_salary: Mapped[int] = mapped_column(Integer, default=0)
    pension_salary: Mapped[int] = mapped_column(Integer, default=0)
    wage_arrears_base: Mapped[Decimal] = mapped_column(Money, default=0)

    note: Mapped[Optional[str]] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("period_id", "employee_id"),)


class SupplementPayment(Base):
    """補充保費繳款追蹤（對應『補充保費計算』的應繳/已繳/溢繳/未繳）。"""
    __tablename__ = "supplement_payment"
    id: Mapped[int] = mapped_column(primary_key=True)
    period_id: Mapped[int] = mapped_column(ForeignKey("pay_period.id", ondelete="CASCADE"), unique=True)
    pay_date: Mapped[Optional[dt.date]] = mapped_column(Date)      # 給付日期
    due_date: Mapped[Optional[dt.date]] = mapped_column(Date)      # 繳款期限
    paid_date: Mapped[Optional[dt.date]] = mapped_column(Date)
    payable: Mapped[Decimal] = mapped_column(Money, default=0)
    paid: Mapped[Decimal] = mapped_column(Money, default=0)
    note: Mapped[Optional[str]] = mapped_column(Text)

    @property
    def outstanding(self) -> Decimal:
        return (self.payable or Decimal(0)) - (self.paid or Decimal(0))
