"""Shift resolution and daily attendance computation."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from ..config import APP_TZ
from ..db import get_setting
from ..utils import (
    dates_in_month,
    iso,
    in_shift_window,
    is_working_day,
    now_local,
    now_utc,
    parse_iso,
    shift_datetime,
)


def get_shift(connection: sqlite3.Connection, shift_id: int | None):
    if shift_id is None:
        return None
    return connection.execute("SELECT * FROM shifts WHERE id = ?", (shift_id,)).fetchone()


def all_shifts(connection: sqlite3.Connection):
    return connection.execute("SELECT * FROM shifts ORDER BY id").fetchall()


def resolve_context(
    connection: sqlite3.Connection,
    moment,
    employee=None,
    explicit_shift_id: int | None = None,
):
    """Return (shift, work_date) for a timestamp.

    Night shifts that cross midnight are attributed to the previous calendar
    day when the event happens before noon.
    """
    local = moment.astimezone(APP_TZ)
    today = local.date()
    yesterday = today - timedelta(days=1)

    shift = get_shift(connection, explicit_shift_id)
    if shift is None and employee is not None:
        date_order = (yesterday, today) if local.hour < 12 else (today, yesterday)
        for candidate_date in date_order:
            assignment = connection.execute(
                "SELECT shift_id FROM shift_assignments "
                "WHERE employee_id = ? AND work_date = ?",
                (employee["id"], candidate_date.isoformat()),
            ).fetchone()
            if assignment:
                shift = get_shift(connection, assignment["shift_id"])
                break
        if shift is None and employee["default_shift_id"]:
            shift = get_shift(connection, employee["default_shift_id"])

    if shift is None:
        for candidate in all_shifts(connection):
            if in_shift_window(
                local, candidate["start_time"], candidate["end_time"], bool(candidate["crosses_midnight"])
            ):
                shift = candidate
                break
    if shift is None:
        shifts = all_shifts(connection)
        shift = shifts[0] if shifts else None

    work_date = yesterday if (shift and shift["crosses_midnight"] and local.hour < 12) else today
    return shift, work_date


def recompute_for(connection: sqlite3.Connection, employee_id: int, work_date: date) -> None:
    employee = connection.execute("SELECT * FROM employees WHERE id = ?", (employee_id,)).fetchone()
    if employee is None:
        return
    if work_date > now_local().date():
        return

    assignment = connection.execute(
        "SELECT shift_id FROM shift_assignments WHERE employee_id = ? AND work_date = ?",
        (employee_id, work_date.isoformat()),
    ).fetchone()
    shift_id = assignment["shift_id"] if assignment else employee["default_shift_id"]
    shift = get_shift(connection, shift_id)
    if shift is None:
        shifts = all_shifts(connection)
        shift = shifts[0] if shifts else None
    if shift is None:
        return

    scheduled_in = shift_datetime(work_date, shift["start_time"])
    scheduled_out = shift_datetime(work_date, shift["end_time"], bool(shift["crosses_midnight"]))

    events = connection.execute(
        "SELECT * FROM attendance_events "
        "WHERE employee_id = ? AND work_date = ? "
        "AND event_type IN ('check_in', 'check_out') "
        "AND status IN ('matched', 'approved') "
        "ORDER BY ts",
        (employee_id, work_date.isoformat()),
    ).fetchall()

    check_ins = [parse_iso(event["ts"]) for event in events if event["event_type"] == "check_in"]
    check_outs = [parse_iso(event["ts"]) for event in events if event["event_type"] == "check_out"]
    check_ins = [value for value in check_ins if value]
    check_outs = [value for value in check_outs if value]

    actual_in = min(check_ins) if check_ins else None
    actual_out = max(check_outs) if check_outs else None
    has_real_checkout = actual_out is not None
    flags: list[str] = []

    if actual_in and not actual_out:
        if now_local() >= scheduled_out:
            actual_out = scheduled_out
            flags.append("missing_out")
        else:
            flags.append("awaiting_checkout")

    holiday = connection.execute(
        "SELECT paid FROM holidays WHERE work_date = ?", (work_date.isoformat(),)
    ).fetchone()

    if actual_in is None:
        if holiday and holiday["paid"]:
            status, units = "holiday", 0.0
        elif now_local() < scheduled_out:
            status, units = "pending", 0.0
            flags.append("awaiting_check_in")
        else:
            status, units = "absent", 1.0
    else:
        late_minutes = max(0.0, (actual_in - scheduled_in).total_seconds() / 60)
        half_day_hours = float(get_setting(connection, "late_half_day_hours", "4"))
        if late_minutes > half_day_hours * 60:
            status, units = "half_day", 0.5
            flags.append("late_over_limit")
        else:
            status, units = "present", 0.0

        # Early checkout rules (only for real checkouts, not auto-closed missing_out).
        if has_real_checkout and actual_out and actual_out > actual_in:
            worked_minutes = (actual_out - actual_in).total_seconds() / 60
            grace_minutes = float(get_setting(connection, "early_checkout_grace_minutes", "30"))
            early_by_minutes = (scheduled_out - actual_out).total_seconds() / 60
            if worked_minutes < 240:
                status, units = "absent", 1.0
                flags.append("worked_lt_4h")
            elif early_by_minutes > grace_minutes:
                # Within 30 min (default grace) of shift end is OK; earlier is half day.
                # Do not override a late-over-limit half day, but do flag it.
                if status == "present":
                    status, units = "half_day", 0.5
                flags.append("early_checkout")

        if holiday and holiday["paid"]:
            # Paid holiday: working is present (no absence deduction). Keep absence
            # only when they didn't actually work a meaningful duration.
            if status == "absent" and flags and "worked_lt_4h" in flags:
                # Worked but too short on a paid holiday: count as half day, not absent.
                status, units = "half_day", 0.0
            elif status == "absent":
                status, units = "holiday", 0.0
            else:
                status = "present"
                units = 0.0

    review_count = connection.execute(
        "SELECT COUNT(*) AS total FROM attendance_events "
        "WHERE employee_id = ? AND work_date = ? AND status = 'review_needed'",
        (employee_id, work_date.isoformat()),
    ).fetchone()["total"]
    if review_count:
        flags.append("review_needed")

    # If someone works on a PAID holiday, create a pending overtime entry for
    # the actual worked time. Only when a real checkout exists; still needs admin approval.
    _sync_paid_holiday_overtime(connection, employee_id, work_date, holiday, actual_in, actual_out if has_real_checkout else None)

    if holiday and not holiday["paid"]:
        connection.execute(
            "DELETE FROM daily_attendance WHERE employee_id = ? AND work_date = ?",
            (employee_id, work_date.isoformat()),
        )
        return

    connection.execute(
        """
        INSERT INTO daily_attendance (
            employee_id, work_date, shift_id, scheduled_in, scheduled_out,
            actual_in, actual_out, computed_status, absence_units,
            manual_status, manual_note, flags, event_ids
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
        ON CONFLICT(employee_id, work_date) DO UPDATE SET
            shift_id = excluded.shift_id,
            scheduled_in = excluded.scheduled_in,
            scheduled_out = excluded.scheduled_out,
            actual_in = excluded.actual_in,
            actual_out = excluded.actual_out,
            computed_status = excluded.computed_status,
            absence_units = excluded.absence_units,
            flags = excluded.flags,
            event_ids = excluded.event_ids
        """,
        (
            employee_id,
            work_date.isoformat(),
            shift["id"],
            iso(scheduled_in),
            iso(scheduled_out),
            iso(actual_in) if actual_in else None,
            iso(actual_out) if actual_out else None,
            status,
            units,
            ",".join(flags),
            ",".join(str(event["id"]) for event in events),
        ),
    )


def recompute_month(connection: sqlite3.Connection, month: str, employees=None) -> None:
    if employees is None:
        employees = connection.execute(
            "SELECT id FROM employees WHERE active = 1"
        ).fetchall()

    for day in dates_in_month(month):
        if not is_working_day(day):
            continue
        for employee in employees:
            recompute_for(connection, employee["id"], day)


def effective_status(row) -> str:
    return row["manual_status"] or row["computed_status"]


def _sync_paid_holiday_overtime(connection: sqlite3.Connection, employee_id: int, work_date: date, holiday, actual_in, actual_out) -> None:
    """Create/update a pending OT request when work happens on a paid holiday.

    - Only applies to paid holidays with both check-in and check-out.
    - Uses actual worked time (real timing). Does NOT auto-approve.
    - Keeps one system-generated entry per employee/date (note-tagged) so
      recompute is idempotent; it won't overwrite an admin's manual decision.
    """
    note_tag = "[auto] Worked on paid holiday"
    existing = connection.execute(
        "SELECT id, status, note FROM overtime_entries WHERE employee_id = ? AND work_date = ? AND note LIKE ?",
        (employee_id, work_date.isoformat(), note_tag + "%"),
    ).fetchone()

    is_paid_holiday = bool(holiday and holiday["paid"])
    if not (is_paid_holiday and actual_in and actual_out and actual_out > actual_in):
        # Remove only a still-pending auto entry if it no longer applies.
        if existing and existing["status"] == "pending":
            connection.execute("DELETE FROM overtime_entries WHERE id = ?", (existing["id"],))
        return

    minutes = int((actual_out - actual_in).total_seconds() // 60)
    if minutes <= 0:
        return
    start_time = actual_in.astimezone(APP_TZ).strftime("%H:%M")
    end_time = actual_out.astimezone(APP_TZ).strftime("%H:%M")
    full_note = f"{note_tag} ({start_time}-{end_time})"

    if existing is None:
        connection.execute(
            "INSERT INTO overtime_entries(employee_id, work_date, start_time, end_time, minutes, note, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
            (employee_id, work_date.isoformat(), start_time, end_time, minutes, full_note, iso(now_utc())),
        )
        return

    # Don't override an admin decision; only refresh while still pending.
    if existing["status"] != "pending":
        return
    connection.execute(
        "UPDATE overtime_entries SET start_time=?, end_time=?, minutes=?, note=? WHERE id=?",
        (start_time, end_time, minutes, full_note, existing["id"]),
    )
