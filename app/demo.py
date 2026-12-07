"""開啟使用虛構資料的本機薪資示範。"""

from __future__ import annotations

import argparse
import datetime as dt
import os
from decimal import Decimal
from tempfile import TemporaryDirectory

DEMO_YEAR = 2026
DEMO_MONTH = 11
DEMO_LEAVES = (("TEA-02", 12, "病假A"), ("TEA-04", 21, "特休假"))


def load_demo(db):
    from sqlalchemy import select

    from .db import BASE_DIR
    from .models import Adjustment, Employee, LeaveRecord, LeaveType, PayPeriod, RateSet, SupervisorScore
    from .seed import seed_employees
    from .services import attendance, leave, payroll, policy, shifts

    seed_employees(db, source="employees.example")
    people = {employee.code: employee for employee in db.scalars(select(Employee)).all()}
    rates = db.scalars(select(RateSet).where(RateSet.year == DEMO_YEAR - 1911)).one()
    period = PayPeriod(year=DEMO_YEAR, month=DEMO_MONTH, rate_set_id=rates.id,
                       revenue=Decimal("1250000"), note="作品集示範資料")
    db.add(period)
    db.flush()

    demo = BASE_DIR / "seed" / "demo"
    schedule = demo / "shifts-2026-11.csv"
    shifts.import_shifts(db, period, schedule.read_bytes(), schedule.name)
    attendance.import_punches(db, period, (demo / "punches-2026-11.csv").read_bytes())
    attendance.rebuild_attendance(
        db, period,
        round_minutes=policy.get_int(db, "shift_round_minutes", 15),
        no_break_hour=policy.get_int(db, "no_break_start_hour", 15),
    )

    for code, day, kind in DEMO_LEAVES:
        employee = people[code]
        leave_type = db.scalars(select(LeaveType).where(LeaveType.code == kind)).one()
        record = LeaveRecord(
            period_id=period.id, employee_id=employee.id, leave_type_id=leave_type.id,
            leave_date=dt.date(DEMO_YEAR, DEMO_MONTH, day), full_day=True,
            minutes=leave.minutes_of(None, None, full_day=True, day_hours=employee.hours_per_day or 8),
            keeps_attendance_bonus=leave_type.keeps_attendance_bonus, pay_ratio=leave_type.pay_ratio,
            note="示範請假",
        )
        record.deduction = leave.calc_deduction(
            record, employee.effective_hourly_at(DEMO_YEAR, DEMO_MONTH))
        db.add(record)

    for index, employee in enumerate(employee for employee in people.values() if employee.is_fulltime):
        db.add(SupervisorScore(
            period_id=period.id, employee_id=employee.id, culture=34 - index,
            communication=8, environment=9, teaching=25 + index, service=9,
            note="示範評分",
        ))
    db.add_all([
        Adjustment(period_id=period.id, employee_id=people["TEA-03"].id,
                   kind="其他津貼", amount=Decimal("600"), note="示範支援津貼"),
        Adjustment(period_id=period.id, employee_id=people["TEA-08"].id,
                   kind="其他代扣", amount=Decimal("-150"), note="示範制服費"),
    ])
    db.flush()
    payroll.run(db, period)
    return period


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8761, help="本機示範連接埠")
    port = parser.parse_args().port

    with TemporaryDirectory(prefix="tea-shop-payroll-demo-") as demo_dir:
        os.environ["PAYROLL_DATA_DIR"] = demo_dir

        import uvicorn

        from .db import SessionLocal, engine
        from .main import app
        from .seed import main as seed_reference_data

        try:
            seed_reference_data()
            with SessionLocal.begin() as db:
                period = load_demo(db)
                payroll_path = f"/periods/{period.id}/payroll"
            print(f"十人薪資示範：http://127.0.0.1:{port}{payroll_path}", flush=True)
            uvicorn.run(app, host="127.0.0.1", port=port)
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
