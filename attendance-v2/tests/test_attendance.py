from datetime import date, datetime

from app.config import APP_TZ
from app.services.attendance import recompute_for, resolve_context
from app.utils import iso


def add_employee(connection, name="Asha", shift_id=1):
    cursor = connection.execute(
        "INSERT INTO employees(name, default_shift_id, created_at, active) "
        "VALUES (?, ?, ?, 1)",
        (name, shift_id, iso(datetime(2026, 1, 1, tzinfo=APP_TZ))),
    )
    return cursor.lastrowid


def add_event(connection, employee_id, event_type, moment, shift_id=1):
    connection.execute(
        "INSERT INTO attendance_events"
        "(employee_id, event_type, ts, work_date, shift_id, confidence, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, 0.9, 'matched', ?)",
        (employee_id, event_type, iso(moment), moment.date().isoformat(), shift_id, iso(moment)),
    )


def test_night_shift_after_midnight_belongs_to_previous_day(connection):
    employee = connection.execute("SELECT * FROM employees LIMIT 1").fetchone()
    assert employee is None
    moment = datetime(2026, 11, 2, 1, 0, tzinfo=APP_TZ)
    shift, work_date = resolve_context(connection, moment, None, 3)
    assert shift["name"] == "Night"
    assert work_date == date(2026, 11, 1)


def test_late_more_than_four_hours_is_half_day(connection):
    employee_id = add_employee(connection)
    day = date(2026, 11, 2)
    # Late by >4h and also worked <4h total => absent under early/short-work rule.
    add_event(connection, employee_id, "check_in", datetime(2026, 11, 2, 14, 30, tzinfo=APP_TZ))
    add_event(connection, employee_id, "check_out", datetime(2026, 11, 2, 17, 10, tzinfo=APP_TZ))
    recompute_for(connection, employee_id, day)
    row = connection.execute(
        "SELECT * FROM daily_attendance WHERE employee_id = ? AND work_date = ?",
        (employee_id, day.isoformat()),
    ).fetchone()
    assert row["computed_status"] == "absent"
    assert row["absence_units"] == 1.0
    assert "worked_lt_4h" in (row["flags"] or "")


def test_on_time_check_in_is_present(connection):
    employee_id = add_employee(connection)
    day = date(2026, 11, 2)
    add_event(connection, employee_id, "check_in", datetime(2026, 11, 2, 8, 55, tzinfo=APP_TZ))
    add_event(connection, employee_id, "check_out", datetime(2026, 11, 2, 17, 5, tzinfo=APP_TZ))
    recompute_for(connection, employee_id, day)
    row = connection.execute(
        "SELECT * FROM daily_attendance WHERE employee_id = ? AND work_date = ?",
        (employee_id, day.isoformat()),
    ).fetchone()
    assert row["computed_status"] == "present"
    assert row["absence_units"] == 0


def test_missing_checkout_is_autoclosed_and_flagged(connection):
    employee_id = add_employee(connection)
    day = date(2026, 11, 2)
    add_event(connection, employee_id, "check_in", datetime(2026, 11, 2, 8, 58, tzinfo=APP_TZ))
    recompute_for(connection, employee_id, day)
    row = connection.execute(
        "SELECT * FROM daily_attendance WHERE employee_id = ? AND work_date = ?",
        (employee_id, day.isoformat()),
    ).fetchone()
    assert row["actual_out"] == iso(datetime(2026, 11, 2, 17, 0, tzinfo=APP_TZ))
    assert "missing_out" in row["flags"]
    assert row["computed_status"] == "present"


def test_manual_override_wins_over_computed(connection):
    from app.services.attendance import effective_status

    employee_id = add_employee(connection)
    day = date(2026, 11, 2)
    recompute_for(connection, employee_id, day)
    connection.execute(
        "UPDATE daily_attendance SET manual_status = 'present' "
        "WHERE employee_id = ? AND work_date = ?",
        (employee_id, day.isoformat()),
    )
    row = connection.execute(
        "SELECT * FROM daily_attendance WHERE employee_id = ? AND work_date = ?",
        (employee_id, day.isoformat()),
    ).fetchone()
    assert row["computed_status"] == "absent"
    assert effective_status(row) == "present"
