from datetime import date, datetime

from app.config import APP_TZ
from app.services.payroll import build_summary
from app.utils import iso


def add_employee(connection, salary=30000):
    cursor = connection.execute(
        "INSERT INTO employees(name, default_shift_id, monthly_salary, created_at, active) "
        "VALUES ('Asha', 1, ?, ?, 1)",
        (salary, iso(datetime(2026, 1, 1, tzinfo=APP_TZ))),
    )
    return cursor.lastrowid


def mark_unpaid_holidays_except(connection, month, keep_days):
    for day in range(1, 31):
        current = date(2026, 11, day)
        if current.weekday() == 6 or day in keep_days:
            continue
        connection.execute(
            "INSERT INTO holidays(work_date, name, paid) VALUES (?, 'Closed', 0)",
            (current.isoformat(),),
        )


def add_half_day_events(connection, employee_id, day):
    connection.execute(
        "INSERT INTO attendance_events"
        "(employee_id, event_type, ts, work_date, shift_id, confidence, status, created_at) "
        "VALUES (?, 'check_in', ?, ?, 1, 0.9, 'matched', ?)",
        (
            employee_id,
            iso(datetime(2026, 11, day, 14, 30, tzinfo=APP_TZ)),
            date(2026, 11, day).isoformat(),
            iso(datetime(2026, 11, day, 14, 30, tzinfo=APP_TZ)),
        ),
    )
    connection.execute(
        "INSERT INTO attendance_events"
        "(employee_id, event_type, ts, work_date, shift_id, confidence, status, created_at) "
        "VALUES (?, 'check_out', ?, ?, 1, 0.9, 'matched', ?)",
        (
            employee_id,
            iso(datetime(2026, 11, day, 17, 5, tzinfo=APP_TZ)),
            date(2026, 11, day).isoformat(),
            iso(datetime(2026, 11, day, 17, 5, tzinfo=APP_TZ)),
        ),
    )


def test_grace_days_and_half_day_deduction(connection):
    employee_id = add_employee(connection)
    # Five working days are kept; all other Mon-Sat days become unpaid holidays.
    keep = {2, 3, 4, 5, 6}
    mark_unpaid_holidays_except(connection, "2026-11", keep)
    add_half_day_events(connection, employee_id, 6)

    summary = build_summary(connection, "2026-11")

    assert summary["working_days"] == 5
    row = summary["rows"][0]
    assert row["absent_days"] == 4
    assert row["half_days"] == 1
    assert row["absence_units"] == 4.5
    assert row["chargeable_units"] == 1.5
    assert row["daily_wage"] == 6000
    assert row["deduction"] == 9000
    assert row["net_salary"] == 21000


def test_overtime_is_added_to_net_salary(connection):
    employee_id = add_employee(connection)
    mark_unpaid_holidays_except(connection, "2026-11", {2})
    connection.execute(
        "INSERT INTO overtime_entries(employee_id, work_date, hours, rate, note) "
        "VALUES (?, '2026-11-02', 4, 250, 'stock take')",
        (employee_id,),
    )
    summary = build_summary(connection, "2026-11")
    row = summary["rows"][0]
    assert row["overtime"] == 1000
    assert row["net_salary"] == row["monthly_salary"] - row["deduction"] + 1000
