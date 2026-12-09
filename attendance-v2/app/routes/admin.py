"""Admin dashboard: employees, shifts, attendance, overtime, export, settings."""

from __future__ import annotations

import csv
import io
import re
import sqlite3
from calendar import monthrange
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from ..auth import admin_required, check_password, is_admin, login_response, logout_response
from ..config import APP_TZ_NAME, COMPANY_NAME, FACE_MODE, REVIEW_DIR
from ..db import audit, db, get_setting, set_setting
from ..face_service import get_face_service
from ..services.attendance import effective_status, recompute_for, recompute_month
from ..templating import templates
from ..utils import iso, now_local, now_utc, parse_iso

router = APIRouter(prefix="/admin")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def render(request: Request, name: str, **context):
    context.setdefault("company", COMPANY_NAME)
    return templates.TemplateResponse(request, name, context)


def current_month() -> str:
    return now_local().strftime("%Y-%m")


def clean_month(value: str | None) -> str:
    return value if value and MONTH_RE.match(value) else current_month()


def month_choices(count: int = 18) -> list[str]:
    today = now_local().date().replace(day=1)
    choices = []
    for _ in range(count):
        choices.append(today.strftime("%Y-%m"))
        today = (today - timedelta(days=1)).replace(day=1)
    return choices


def as_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def as_int(value, default: int | None = None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/admin"):
    if is_admin(request):
        return RedirectResponse("/admin", status_code=303)
    return render(request, "admin/login.html", next=next, error=None)


@router.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, password: str = Form(...), next: str = Form("/admin")):
    if not check_password(password):
        return render(
            request,
            "admin/login.html",
            next=next,
            error="Wrong password.",
        )
    return login_response(next)


@router.get("/logout")
def logout():
    return logout_response()


@router.get("", response_class=HTMLResponse)
def dashboard(request: Request, admin: bool = Depends(admin_required)):
    today = now_local().date().isoformat()
    with db() as connection:
        counts = {
            "employees": connection.execute(
                "SELECT COUNT(*) AS total FROM employees WHERE active = 1"
            ).fetchone()["total"],
            "reviews": connection.execute(
                "SELECT COUNT(*) AS total FROM attendance_events WHERE status = 'review_needed'"
            ).fetchone()["total"],
            "today_events": connection.execute(
                "SELECT COUNT(*) AS total FROM attendance_events WHERE work_date = ?",
                (today,),
            ).fetchone()["total"],
            "overtime_pending": connection.execute(
                "SELECT COUNT(*) AS total FROM overtime_entries WHERE status = 'pending'"
            ).fetchone()["total"],
        }
        recent = connection.execute(
            "SELECT e.*, emp.name AS employee_name, s.name AS shift_name "
            "FROM attendance_events e "
            "LEFT JOIN employees emp ON emp.id = e.employee_id "
            "LEFT JOIN shifts s ON s.id = e.shift_id "
            "ORDER BY e.ts DESC LIMIT 10"
        ).fetchall()
        audits = connection.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT 8"
        ).fetchall()
        today_status = connection.execute(
            "SELECT d.*, emp.name, s.name AS shift_name FROM daily_attendance d "
            "JOIN employees emp ON emp.id = d.employee_id "
            "LEFT JOIN shifts s ON s.id = d.shift_id "
            "WHERE d.work_date = ? ORDER BY emp.name",
            (today,),
        ).fetchall()
    return render(
        request,
        "admin/dashboard.html",
        counts=counts,
        recent=recent,
        audits=audits,
        today_status=today_status,
        today=now_local().strftime("%A, %d %b %Y"),
        effective_status=effective_status,
    )


# ---------------------------------------------------------------------------
# Employees
# ---------------------------------------------------------------------------


@router.get("/employees", response_class=HTMLResponse)
def employees(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        rows = connection.execute(
            "SELECT emp.*, s.name AS shift_name FROM employees emp "
            "LEFT JOIN shifts s ON s.id = emp.default_shift_id "
            "ORDER BY emp.active DESC, emp.name"
        ).fetchall()
    return render(request, "admin/employees.html", employees=rows)


@router.get("/employees/new", response_class=HTMLResponse)
def employee_new(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        shifts = connection.execute("SELECT * FROM shifts ORDER BY id").fetchall()
    return render(
        request,
        "admin/employee_form.html",
        employee=None,
        shifts=shifts,
        error=None,
    )


@router.post("/employees/new", response_class=HTMLResponse)
def employee_create(
    request: Request,
    name: str = Form(...),
    code: str = Form(""),
    email: str = Form(""),
    default_shift_id: str = Form(""),
    pin: str = Form(""),
    admin: bool = Depends(admin_required),
):
    code = code.strip() or None
    with db() as connection:
        shifts = connection.execute("SELECT * FROM shifts ORDER BY id").fetchall()
        if code and connection.execute(
            "SELECT 1 FROM employees WHERE code = ?", (code,)
        ).fetchone():
            return render(
                request,
                "admin/employee_form.html",
                employee=None,
                shifts=shifts,
                error="Employee code already exists.",
            )
        pin_value = pin.strip() or None
        if pin_value and connection.execute(
            "SELECT 1 FROM employees WHERE pin = ? AND active = 1", (pin_value,)
        ).fetchone():
            return render(
                request,
                "admin/employee_form.html",
                employee=None,
                shifts=shifts,
                error="That PIN is already used by another active employee.",
            )
        cursor = connection.execute(
            "INSERT INTO employees(name, code, email, default_shift_id, pin, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                name.strip(),
                code,
                email.strip() or None,
                as_int(default_shift_id),
                pin_value,
                iso(now_utc()),
            ),
        )
        employee_id = cursor.lastrowid
        audit(connection, "employee_create", f"id={employee_id} name={name}")
    return RedirectResponse(f"/admin/employees/{employee_id}/enroll", status_code=303)


@router.get("/employees/{employee_id}/edit", response_class=HTMLResponse)
def employee_edit(request: Request, employee_id: int, admin: bool = Depends(admin_required)):
    with db() as connection:
        employee = connection.execute(
            "SELECT * FROM employees WHERE id = ?", (employee_id,)
        ).fetchone()
        shifts = connection.execute("SELECT * FROM shifts ORDER BY id").fetchall()
    if employee is None:
        return RedirectResponse("/admin/employees", status_code=303)
    return render(
        request,
        "admin/employee_form.html",
        employee=employee,
        shifts=shifts,
        error=None,
    )


@router.post("/employees/{employee_id}/edit", response_class=HTMLResponse)
def employee_update(
    request: Request,
    employee_id: int,
    name: str = Form(...),
    code: str = Form(""),
    email: str = Form(""),
    default_shift_id: str = Form(""),
    pin: str = Form(""),
    admin: bool = Depends(admin_required),
):
    code = code.strip() or None
    with db() as connection:
        employee = connection.execute(
            "SELECT * FROM employees WHERE id = ?", (employee_id,)
        ).fetchone()
        shifts = connection.execute("SELECT * FROM shifts ORDER BY id").fetchall()
        if employee is None:
            return RedirectResponse("/admin/employees", status_code=303)
        if code and connection.execute(
            "SELECT 1 FROM employees WHERE code = ? AND id != ?", (code, employee_id)
        ).fetchone():
            return render(
                request,
                "admin/employee_form.html",
                employee=employee,
                shifts=shifts,
                error="Employee code already exists.",
            )
        pin_value = pin.strip() or employee["pin"]
        if pin_value and connection.execute(
            "SELECT 1 FROM employees WHERE pin = ? AND active = 1 AND id != ?",
            (pin_value, employee_id),
        ).fetchone():
            return render(
                request,
                "admin/employee_form.html",
                employee=employee,
                shifts=shifts,
                error="That PIN is already used by another active employee.",
            )
        connection.execute(
            "UPDATE employees SET name = ?, code = ?, email = ?, default_shift_id = ?, "
            "pin = ? WHERE id = ?",
            (
                name.strip(),
                code,
                email.strip() or None,
                as_int(default_shift_id),
                pin_value,
                employee_id,
            ),
        )
        audit(connection, "employee_update", f"id={employee_id} name={name}")
    return RedirectResponse("/admin/employees", status_code=303)


@router.post("/employees/{employee_id}/toggle")
def employee_toggle(employee_id: int, admin: bool = Depends(admin_required)):
    with db() as connection:
        employee = connection.execute(
            "SELECT active, name FROM employees WHERE id = ?", (employee_id,)
        ).fetchone()
        if employee:
            connection.execute(
                "UPDATE employees SET active = ? WHERE id = ?",
                (0 if employee["active"] else 1, employee_id),
            )
            audit(
                connection,
                "employee_toggle",
                f"id={employee_id} active={0 if employee['active'] else 1}",
            )
    return RedirectResponse("/admin/employees", status_code=303)


@router.get("/employees/{employee_id}", response_class=HTMLResponse)
def employee_profile(request: Request, employee_id: int, month: str = "", admin: bool = Depends(admin_required)):
    month = clean_month(month)
    with db() as connection:
        employee = connection.execute(
            "SELECT emp.*, s.name AS shift_name FROM employees emp "
            "LEFT JOIN shifts s ON s.id = emp.default_shift_id WHERE emp.id = ?",
            (employee_id,),
        ).fetchone()
        if employee is None:
            return RedirectResponse("/admin/employees", status_code=303)
        recompute_month(connection, month, [employee])
        daily = {
            row["work_date"]: row
            for row in connection.execute(
                "SELECT d.*, s.name AS shift_name FROM daily_attendance d "
                "LEFT JOIN shifts s ON s.id = d.shift_id "
                "WHERE d.employee_id = ? AND d.work_date LIKE ?",
                (employee_id, f"{month}-%"),
            ).fetchall()
        }
        holidays = {
            row["work_date"]: row["name"]
            for row in connection.execute(
                "SELECT work_date, name FROM holidays WHERE work_date LIKE ?", (f"{month}-%",)
            ).fetchall()
        }
        overtime = connection.execute(
            "SELECT * FROM overtime_entries WHERE employee_id = ? AND work_date LIKE ? "
            "ORDER BY work_date DESC, id DESC",
            (employee_id, f"{month}-%"),
        ).fetchall()

    year, mon = (int(part) for part in month.split("-"))
    first_weekday, days_in_month = monthrange(year, mon)  # Monday=0
    weeks = []
    week = [None] * first_weekday
    counts = {"present": 0, "half_day": 0, "absent": 0, "holiday": 0, "pending": 0}
    today = now_local().date().isoformat()
    approved_overtime_minutes = 0
    for day in range(1, days_in_month + 1):
        work_date = f"{month}-{day:02d}"
        row = daily.get(work_date)
        status = effective_status(row) if row else ("holiday" if work_date in holidays else None)
        if row is None and work_date in holidays:
            status = "holiday"
        if status in counts:
            counts[status] += 1
        worked = None
        if row and row["actual_in"] and row["actual_out"]:
            ain = parse_iso(row["actual_in"])
            aout = parse_iso(row["actual_out"])
            if ain and aout and aout > ain:
                worked = _format_minutes(int((aout - ain).total_seconds() // 60))
        week.append({
            "day": day,
            "date": work_date,
            "status": status,
            "holiday": holidays.get(work_date),
            "is_today": work_date == today,
            "actual_in": row["actual_in"] if row else None,
            "actual_out": row["actual_out"] if row else None,
            "worked": worked,
            "flags": row["flags"] if row else None,
        })
        if len(week) == 7:
            weeks.append(week)
            week = []
    if week:
        week.extend([None] * (7 - len(week)))
        weeks.append(week)

    for entry in overtime:
        if entry["status"] == "approved":
            approved_overtime_minutes += int(entry["minutes"] or 0)

    prev_month_date = (date(year, mon, 1) - timedelta(days=1)).replace(day=1)
    next_month_date = (date(year, mon, 28) + timedelta(days=10)).replace(day=1)
    return render(
        request,
        "admin/employee_profile.html",
        employee=employee,
        month=month,
        months=month_choices(),
        weeks=weeks,
        counts=counts,
        overtime=overtime,
        approved_overtime_minutes=approved_overtime_minutes,
        format_minutes=_format_minutes,
        prev_month=prev_month_date.strftime("%Y-%m"),
        next_month=next_month_date.strftime("%Y-%m"),
    )


@router.get("/employees/{employee_id}/enroll", response_class=HTMLResponse)
def employee_enroll(request: Request, employee_id: int, admin: bool = Depends(admin_required)):
    with db() as connection:
        employee = connection.execute(
            "SELECT * FROM employees WHERE id = ?", (employee_id,)
        ).fetchone()
    if employee is None:
        return RedirectResponse("/admin/employees", status_code=303)
    return render(request, "admin/enroll.html", employee=employee)


@router.post("/api/enroll")
async def enroll(employee_id: int = Form(...), frames: list[UploadFile] = File(...)):
    images = [await frame.read() for frame in frames[:10]]
    images = [data for data in images if data]
    result = get_face_service().embed_frames(images)
    if result["valid_frames"] < 3 or not result["embedding"]:
        return JSONResponse(
            {
                "status": "error",
                "message": f"Only {result['valid_frames']} usable frame(s). Need at least 3 "
                "with exactly one face, good light, and looking at the camera.",
            },
            status_code=400,
        )
    with db() as connection:
        employee = connection.execute(
            "SELECT name FROM employees WHERE id = ?", (employee_id,)
        ).fetchone()
        if employee is None:
            return JSONResponse({"status": "error", "message": "Employee not found."}, status_code=404)
        connection.execute(
            "UPDATE employees SET face_embedding = ? WHERE id = ?",
            (result["embedding"], employee_id),
        )
        audit(connection, "face_enroll", f"id={employee_id} name={employee['name']}")
    return JSONResponse(
        {
            "status": "ok",
            "message": f"Enrollment saved using {result['valid_frames']} frames.",
            "valid_frames": result["valid_frames"],
        }
    )


# ---------------------------------------------------------------------------
# Shifts / assignments / holidays
# ---------------------------------------------------------------------------


@router.get("/shifts", response_class=HTMLResponse)
def shifts(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        rows = connection.execute("SELECT * FROM shifts ORDER BY id").fetchall()
        counts = {
            row["shift_id"]: row["total"]
            for row in connection.execute(
                "SELECT default_shift_id AS shift_id, COUNT(*) AS total FROM employees "
                "WHERE default_shift_id IS NOT NULL GROUP BY default_shift_id"
            ).fetchall()
        }
    return render(request, "admin/shifts.html", shifts=rows, counts=counts)


@router.post("/shifts/new")
def shift_create(
    name: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    crosses_midnight: str = Form(""),
    admin: bool = Depends(admin_required),
):
    with db() as connection:
        try:
            connection.execute(
                "INSERT INTO shifts(name, start_time, end_time, crosses_midnight) VALUES (?, ?, ?, ?)",
                (name.strip(), start_time, end_time, 1 if crosses_midnight else 0),
            )
            audit(connection, "shift_create", f"name={name}")
        except sqlite3.IntegrityError:
            pass
    return RedirectResponse("/admin/shifts", status_code=303)


@router.post("/shifts/{shift_id}/edit")
def shift_update(
    shift_id: int,
    name: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    crosses_midnight: str = Form(""),
    admin: bool = Depends(admin_required),
):
    with db() as connection:
        connection.execute(
            "UPDATE shifts SET name = ?, start_time = ?, end_time = ?, crosses_midnight = ? WHERE id = ?",
            (name.strip(), start_time, end_time, 1 if crosses_midnight else 0, shift_id),
        )
        audit(connection, "shift_update", f"id={shift_id} name={name}")
    return RedirectResponse("/admin/shifts", status_code=303)


@router.get("/assignments", response_class=HTMLResponse)
def assignments(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        employees = connection.execute(
            "SELECT * FROM employees WHERE active = 1 ORDER BY name"
        ).fetchall()
        shifts = connection.execute("SELECT * FROM shifts ORDER BY id").fetchall()
        rows = connection.execute(
            "SELECT a.*, emp.name AS employee_name, s.name AS shift_name "
            "FROM shift_assignments a "
            "JOIN employees emp ON emp.id = a.employee_id "
            "JOIN shifts s ON s.id = a.shift_id "
            "ORDER BY a.work_date DESC, emp.name LIMIT 100"
        ).fetchall()
    return render(
        request,
        "admin/assignments.html",
        employees=employees,
        shifts=shifts,
        assignments=rows,
        today=now_local().date().isoformat(),
    )


@router.post("/assignments")
def assignment_save(
    employee_id: int = Form(...),
    work_date: str = Form(...),
    shift_id: int = Form(...),
    admin: bool = Depends(admin_required),
):
    with db() as connection:
        connection.execute(
            "INSERT INTO shift_assignments(employee_id, work_date, shift_id) VALUES (?, ?, ?) "
            "ON CONFLICT(employee_id, work_date) DO UPDATE SET shift_id = excluded.shift_id",
            (employee_id, work_date, shift_id),
        )
        recompute_for(connection, employee_id, date.fromisoformat(work_date))
        audit(connection, "assignment_save", f"employee={employee_id} date={work_date} shift={shift_id}")
    return RedirectResponse("/admin/assignments", status_code=303)


@router.post("/assignments/{assignment_id}/delete")
def assignment_delete(assignment_id: int, admin: bool = Depends(admin_required)):
    with db() as connection:
        row = connection.execute(
            "SELECT * FROM shift_assignments WHERE id = ?", (assignment_id,)
        ).fetchone()
        if row:
            connection.execute("DELETE FROM shift_assignments WHERE id = ?", (assignment_id,))
            recompute_for(connection, row["employee_id"], date.fromisoformat(row["work_date"]))
            audit(connection, "assignment_delete", f"id={assignment_id}")
    return RedirectResponse("/admin/assignments", status_code=303)


@router.get("/holidays", response_class=HTMLResponse)
def holidays(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        rows = connection.execute("SELECT * FROM holidays ORDER BY work_date DESC").fetchall()
    return render(request, "admin/holidays.html", holidays=rows, today=now_local().date().isoformat())


@router.post("/holidays")
def holiday_create(
    work_date: str = Form(...),
    name: str = Form(...),
    paid: str = Form(""),
    admin: bool = Depends(admin_required),
):
    with db() as connection:
        connection.execute(
            "INSERT INTO holidays(work_date, name, paid) VALUES (?, ?, ?) "
            "ON CONFLICT(work_date) DO UPDATE SET name = excluded.name, paid = excluded.paid",
            (work_date, name.strip(), 1 if paid else 0),
        )
        recompute_month(connection, work_date[:7])
        audit(connection, "holiday_save", f"date={work_date} name={name}")
    return RedirectResponse("/admin/holidays", status_code=303)


@router.post("/holidays/{work_date}/delete")
def holiday_delete(work_date: str, admin: bool = Depends(admin_required)):
    with db() as connection:
        connection.execute("DELETE FROM holidays WHERE work_date = ?", (work_date,))
        recompute_month(connection, work_date[:7])
        audit(connection, "holiday_delete", f"date={work_date}")
    return RedirectResponse("/admin/holidays", status_code=303)


# ---------------------------------------------------------------------------
# Review queue
# ---------------------------------------------------------------------------


@router.get("/review", response_class=HTMLResponse)
def review_queue(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        events = connection.execute(
            "SELECT e.*, emp.name AS candidate_name, s.name AS shift_name "
            "FROM attendance_events e "
            "LEFT JOIN employees emp ON emp.id = e.employee_id "
            "LEFT JOIN shifts s ON s.id = e.shift_id "
            "WHERE e.status = 'review_needed' ORDER BY e.ts DESC"
        ).fetchall()
        employees = connection.execute(
            "SELECT id, name, code FROM employees WHERE active = 1 ORDER BY name"
        ).fetchall()
    return render(request, "admin/review.html", events=events, employees=employees)


@router.get("/review/{event_id}/photo")
def review_photo(event_id: int, admin: bool = Depends(admin_required)):
    with db() as connection:
        event = connection.execute(
            "SELECT image_path FROM attendance_events WHERE id = ?", (event_id,)
        ).fetchone()
    if event is None or not event["image_path"]:
        raise HTTPException(status_code=404, detail="No photo for this event")
    path = (REVIEW_DIR / event["image_path"]).resolve()
    if REVIEW_DIR.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="Photo not found")
    return FileResponse(path, media_type="image/jpeg")


def _delete_review_photo(connection, event) -> None:
    """Remove the review snapshot once the event has been decided."""
    name = event["image_path"]
    if not name:
        return
    path = (REVIEW_DIR / name).resolve()
    if REVIEW_DIR.resolve() in path.parents and path.is_file():
        path.unlink(missing_ok=True)
    connection.execute(
        "UPDATE attendance_events SET image_path = NULL WHERE id = ?", (event["id"],)
    )


@router.post("/review/{event_id}")
def review_resolve(
    event_id: int,
    employee_id: str = Form(""),
    decision: str = Form(...),
    note: str = Form(""),
    admin: bool = Depends(admin_required),
):
    with db() as connection:
        event = connection.execute(
            "SELECT * FROM attendance_events WHERE id = ?", (event_id,)
        ).fetchone()
        if event is None:
            return RedirectResponse("/admin/review", status_code=303)
        resolved = False
        if decision == "reject":
            connection.execute(
                "UPDATE attendance_events SET status = 'rejected', note = ?, reviewed_by = 'admin', "
                "reviewed_at = ? WHERE id = ?",
                (note or event["note"], iso(now_utc()), event_id),
            )
            audit(connection, "review_reject", f"event={event_id}")
            resolved = True
        else:
            resolved_employee = as_int(employee_id) or event["employee_id"]
            if resolved_employee:
                connection.execute(
                    "UPDATE attendance_events SET employee_id = ?, status = 'approved', "
                    "note = ?, reviewed_by = 'admin', reviewed_at = ? WHERE id = ?",
                    (
                        resolved_employee,
                        note or event["note"],
                        iso(now_utc()),
                        event_id,
                    ),
                )
                recompute_for(
                    connection,
                    resolved_employee,
                    date.fromisoformat(event["work_date"]),
                )
                audit(connection, "review_approve", f"event={event_id} employee={resolved_employee}")
                resolved = True
            else:
                connection.execute(
                    "UPDATE attendance_events SET note = ?, reviewed_by = 'admin', reviewed_at = ? "
                    "WHERE id = ?",
                    (note or event["note"], iso(now_utc()), event_id),
                )
        if resolved:
            _delete_review_photo(connection, event)
        recompute_month(connection, event["work_date"][:7])
    return RedirectResponse("/admin/review", status_code=303)


# ---------------------------------------------------------------------------
# Daily attendance / overtime
# ---------------------------------------------------------------------------


@router.get("/daily", response_class=HTMLResponse)
def daily(request: Request, month: str = "", admin: bool = Depends(admin_required)):
    month = clean_month(month or None)
    with db() as connection:
        recompute_month(connection, month)
        rows = connection.execute(
            "SELECT d.*, emp.name, s.name AS shift_name, d.computed_status AS computed_status "
            "FROM daily_attendance d "
            "JOIN employees emp ON emp.id = d.employee_id "
            "LEFT JOIN shifts s ON s.id = d.shift_id "
            "WHERE d.work_date LIKE ? ORDER BY d.work_date DESC, emp.name",
            (f"{month}-%",),
        ).fetchall()
    return render(
        request,
        "admin/daily.html",
        month=month,
        months=month_choices(),
        rows=rows,
        effective_status=effective_status,
    )


@router.post("/daily/{employee_id}/{work_date}")
def daily_override(
    employee_id: int,
    work_date: str,
    month: str = Form(...),
    manual_status: str = Form(""),
    manual_note: str = Form(""),
    admin: bool = Depends(admin_required),
):
    with db() as connection:
        connection.execute(
            "UPDATE daily_attendance SET manual_status = ?, manual_note = ? "
            "WHERE employee_id = ? AND work_date = ?",
            (
                manual_status or None,
                manual_note.strip() or None,
                employee_id,
                work_date,
            ),
        )
        audit(
            connection,
            "daily_override",
            f"employee={employee_id} date={work_date} status={manual_status or 'auto'}",
        )
    return RedirectResponse(f"/admin/daily?month={quote(month)}", status_code=303)



def _parse_hhmm(value: str) -> int | None:
    try:
        hour, minute = (int(part) for part in value.split(":")[:2])
    except Exception:
        return None
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return None
    return hour * 60 + minute


def _overtime_minutes(start_time: str, end_time: str) -> int | None:
    start = _parse_hhmm(start_time)
    end = _parse_hhmm(end_time)
    if start is None or end is None:
        return None
    minutes = end - start
    if minutes <= 0:
        return None
    return minutes


def _format_minutes(minutes: int | None) -> str:
    if minutes is None:
        return "—"
    minutes = int(minutes)
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours}h {mins}m"
    if hours:
        return f"{hours}h"
    return f"{mins}m"


@router.get("/overtime", response_class=HTMLResponse)
def overtime(request: Request, month: str = "", error: str = "", admin: bool = Depends(admin_required)):
    month = clean_month(month)
    with db() as connection:
        employees = connection.execute(
            "SELECT id, name FROM employees WHERE active = 1 ORDER BY name"
        ).fetchall()
        rows = connection.execute(
            "SELECT o.*, emp.name FROM overtime_entries o "
            "JOIN employees emp ON emp.id = o.employee_id "
            "WHERE o.work_date LIKE ? ORDER BY "
            "CASE o.status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, "
            "o.work_date DESC, o.id DESC",
            (f"{month}-%",),
        ).fetchall()
        totals = connection.execute(
            "SELECT "
            "COALESCE(SUM(CASE WHEN status='approved' THEN minutes ELSE 0 END), 0) AS approved_minutes, "
            "COALESCE(SUM(CASE WHEN status='pending' THEN minutes ELSE 0 END), 0) AS pending_minutes "
            "FROM overtime_entries WHERE work_date LIKE ?",
            (f"{month}-%",),
        ).fetchone()
    return render(
        request,
        "admin/overtime.html",
        rows=rows,
        employees=employees,
        month=month,
        months=month_choices(),
        today=now_local().date().isoformat(),
        totals=totals,
        format_minutes=_format_minutes,
        error="End time must be after start time." if error == "invalid_time" else None,
    )


@router.post("/overtime")
def overtime_create(
    employee_id: int = Form(...),
    work_date: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    note: str = Form(""),
    admin: bool = Depends(admin_required),
):
    month = clean_month(work_date[:7])
    minutes = _overtime_minutes(start_time, end_time)
    if minutes is None:
        return RedirectResponse(
            f"/admin/overtime?month={quote(month)}&error=invalid_time", status_code=303
        )
    with db() as connection:
        connection.execute(
            "INSERT INTO overtime_entries(employee_id, work_date, start_time, end_time, minutes, note, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
            (
                employee_id,
                work_date,
                start_time,
                end_time,
                minutes,
                note.strip() or None,
                iso(now_utc()),
            ),
        )
        audit(connection, "overtime_request", f"employee={employee_id} date={work_date} {start_time}-{end_time} ({minutes}m)")
    return RedirectResponse(f"/admin/overtime?month={quote(month)}", status_code=303)


@router.post("/overtime/{entry_id}/approve")
def overtime_approve(entry_id: int, month: str = Form(...), admin: bool = Depends(admin_required)):
    with db() as connection:
        row = connection.execute("SELECT * FROM overtime_entries WHERE id = ?", (entry_id,)).fetchone()
        if row:
            connection.execute(
                "UPDATE overtime_entries SET status='approved', reviewed_at=?, reviewed_by='admin' WHERE id=?",
                (iso(now_utc()), entry_id),
            )
            audit(connection, "overtime_approve", f"id={entry_id} employee={row['employee_id']} date={row['work_date']}")
    return RedirectResponse(f"/admin/overtime?month={quote(clean_month(month))}", status_code=303)


@router.post("/overtime/{entry_id}/reject")
def overtime_reject(entry_id: int, month: str = Form(...), admin: bool = Depends(admin_required)):
    with db() as connection:
        row = connection.execute("SELECT * FROM overtime_entries WHERE id = ?", (entry_id,)).fetchone()
        if row:
            connection.execute(
                "UPDATE overtime_entries SET status='rejected', reviewed_at=?, reviewed_by='admin' WHERE id=?",
                (iso(now_utc()), entry_id),
            )
            audit(connection, "overtime_reject", f"id={entry_id} employee={row['employee_id']} date={row['work_date']}")
    return RedirectResponse(f"/admin/overtime?month={quote(clean_month(month))}", status_code=303)


@router.post("/overtime/{entry_id}/delete")
def overtime_delete(entry_id: int, month: str = Form(...), admin: bool = Depends(admin_required)):
    with db() as connection:
        connection.execute("DELETE FROM overtime_entries WHERE id = ?", (entry_id,))
        audit(connection, "overtime_delete", f"id={entry_id}")
    return RedirectResponse(f"/admin/overtime?month={quote(clean_month(month))}", status_code=303)


# ---------------------------------------------------------------------------
# Attendance export (no money)
# ---------------------------------------------------------------------------


def _month_status_rows(connection, month: str):
    recompute_month(connection, month)
    rows = connection.execute(
        """
        SELECT emp.id, emp.name, emp.code,
               SUM(CASE WHEN COALESCE(d.manual_status, d.computed_status) = 'present' THEN 1 ELSE 0 END) AS present_days,
               SUM(CASE WHEN COALESCE(d.manual_status, d.computed_status) = 'half_day' THEN 1 ELSE 0 END) AS half_days,
               SUM(CASE WHEN COALESCE(d.manual_status, d.computed_status) = 'absent' THEN 1 ELSE 0 END) AS absent_days,
               SUM(CASE WHEN COALESCE(d.manual_status, d.computed_status) = 'holiday' THEN 1 ELSE 0 END) AS holiday_days,
               SUM(CASE WHEN COALESCE(d.manual_status, d.computed_status) = 'pending' THEN 1 ELSE 0 END) AS pending_days
        FROM employees emp
        LEFT JOIN daily_attendance d ON d.employee_id = emp.id AND d.work_date LIKE ?
        WHERE emp.active = 1
        GROUP BY emp.id
        ORDER BY emp.name
        """,
        (f"{month}-%",),
    ).fetchall()
    overtime = {
        row["employee_id"]: row["minutes"]
        for row in connection.execute(
            "SELECT employee_id, COALESCE(SUM(minutes), 0) AS minutes FROM overtime_entries "
            "WHERE work_date LIKE ? AND status = 'approved' GROUP BY employee_id",
            (f"{month}-%",),
        ).fetchall()
    }
    result = []
    for row in rows:
        minutes = int(overtime.get(row["id"], 0) or 0)
        result.append({
            "employee_id": row["id"],
            "name": row["name"],
            "code": row["code"] or "",
            "present_days": int(row["present_days"] or 0),
            "half_days": int(row["half_days"] or 0),
            "absent_days": int(row["absent_days"] or 0),
            "holiday_days": int(row["holiday_days"] or 0),
            "pending_days": int(row["pending_days"] or 0),
            "approved_overtime_minutes": minutes,
            "approved_overtime": _format_minutes(minutes),
        })
    return result


@router.get("/export", response_class=HTMLResponse)
def export_page(request: Request, month: str = "", admin: bool = Depends(admin_required)):
    month = clean_month(month)
    with db() as connection:
        rows = _month_status_rows(connection, month)
    return render(request, "admin/export.html", month=month, months=month_choices(), rows=rows)


@router.get("/export/download")
def export_download(month: str = "", admin: bool = Depends(admin_required)):
    month = clean_month(month)
    with db() as connection:
        rows = _month_status_rows(connection, month)
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=[
        "name", "code", "present_days", "half_days", "absent_days", "holiday_days", "pending_days",
        "approved_overtime_minutes", "approved_overtime",
    ])
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row[k] for k in writer.fieldnames})
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="attendance-{month}.csv"'},
    )
# ---------------------------------------------------------------------------
# Settings / audit
# ---------------------------------------------------------------------------


@router.get("/settings", response_class=HTMLResponse)
def settings(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        values = {
            "confidence_threshold": get_setting(connection, "confidence_threshold", "0.35"),
            "late_half_day_hours": get_setting(connection, "late_half_day_hours", "4"),
            "early_checkout_grace_minutes": get_setting(connection, "early_checkout_grace_minutes", "30"),
        }
    return render(
        request,
        "admin/settings.html",
        values=values,
        config_status={
            "face_mode": FACE_MODE,
            "timezone": APP_TZ_NAME,
        },
    )


@router.post("/settings")
def settings_save(
    confidence_threshold: str = Form(...),
    late_half_day_hours: str = Form(...),
    early_checkout_grace_minutes: str = Form(...),
    admin: bool = Depends(admin_required),
):
    with db() as connection:
        threshold = min(1.0, max(0.0, as_float(confidence_threshold, 0.35)))
        set_setting(connection, "confidence_threshold", str(threshold))
        set_setting(connection, "late_half_day_hours", str(max(0.0, as_float(late_half_day_hours, 4))))
        set_setting(connection, "early_checkout_grace_minutes", str(max(0.0, as_float(early_checkout_grace_minutes, 30))))
        audit(connection, "settings_update", "confidence/late/early-checkout threshold")
    return RedirectResponse("/admin/settings", status_code=303)


@router.get("/audit", response_class=HTMLResponse)
def audit_log(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        rows = connection.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 500").fetchall()
    return render(request, "admin/audit.html", rows=rows)
