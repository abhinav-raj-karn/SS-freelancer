"""Admin dashboard: employees, shifts, attendance, reports, settings."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from ..auth import admin_required, check_password, is_admin, login_response, logout_response
from ..config import (
    APP_TZ_NAME,
    COMPANY_NAME,
    DISCORD_WEBHOOK_URL,
    FACE_MODE,
    REPORTS_DIR,
    REVIEW_DIR,
    SMTP_HOST,
    SMTP_TO,
)
from ..db import audit, db, get_setting, set_setting
from ..face_service import get_face_service
from ..services.attendance import effective_status, recompute_for, recompute_month
from ..services.reports import approve_and_send, draft_or_refresh
from ..templating import templates
from ..utils import iso, now_local, now_utc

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
            "reports": connection.execute(
                "SELECT COUNT(*) AS total FROM salary_reports"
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
    monthly_salary: str = Form("0"),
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
            "INSERT INTO employees(name, code, email, default_shift_id, monthly_salary, pin, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                name.strip(),
                code,
                email.strip() or None,
                as_int(default_shift_id),
                as_float(monthly_salary),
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
    monthly_salary: str = Form("0"),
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
            "monthly_salary = ?, pin = ? WHERE id = ?",
            (
                name.strip(),
                code,
                email.strip() or None,
                as_int(default_shift_id),
                as_float(monthly_salary),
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


@router.get("/overtime", response_class=HTMLResponse)
def overtime(request: Request, month: str = "", admin: bool = Depends(admin_required)):
    month = clean_month(month or None)
    with db() as connection:
        employees = connection.execute(
            "SELECT id, name FROM employees WHERE active = 1 ORDER BY name"
        ).fetchall()
        rows = connection.execute(
            "SELECT o.*, emp.name FROM overtime_entries o "
            "JOIN employees emp ON emp.id = o.employee_id "
            "WHERE o.work_date LIKE ? ORDER BY o.work_date DESC, emp.name",
            (f"{month}-%",),
        ).fetchall()
    return render(
        request,
        "admin/overtime.html",
        month=month,
        months=month_choices(),
        employees=employees,
        rows=rows,
        today=now_local().date().isoformat(),
    )


@router.post("/overtime")
def overtime_create(
    employee_id: int = Form(...),
    work_date: str = Form(...),
    hours: str = Form(...),
    rate: str = Form("0"),
    note: str = Form(""),
    month: str = Form(...),
    admin: bool = Depends(admin_required),
):
    with db() as connection:
        connection.execute(
            "INSERT INTO overtime_entries(employee_id, work_date, hours, rate, note) VALUES (?, ?, ?, ?, ?)",
            (employee_id, work_date, as_float(hours), as_float(rate), note.strip() or None),
        )
        audit(connection, "overtime_create", f"employee={employee_id} date={work_date} hours={hours}")
    return RedirectResponse(f"/admin/overtime?month={quote(month)}", status_code=303)


@router.post("/overtime/{entry_id}/delete")
def overtime_delete(entry_id: int, month: str = Form(...), admin: bool = Depends(admin_required)):
    with db() as connection:
        connection.execute("DELETE FROM overtime_entries WHERE id = ?", (entry_id,))
        audit(connection, "overtime_delete", f"id={entry_id}")
    return RedirectResponse(f"/admin/overtime?month={quote(month)}", status_code=303)


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


@router.get("/reports", response_class=HTMLResponse)
def reports(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        rows = connection.execute(
            "SELECT * FROM salary_reports ORDER BY id DESC LIMIT 50"
        ).fetchall()
    return render(request, "admin/reports.html", reports=rows, months=month_choices())


@router.post("/reports/generate")
def report_generate(month: str = Form(...), admin: bool = Depends(admin_required)):
    month = clean_month(month)
    with db() as connection:
        result = draft_or_refresh(connection, month)
    return RedirectResponse(f"/admin/reports/{result['report_id']}", status_code=303)


@router.get("/reports/{report_id}", response_class=HTMLResponse)
def report_view(
    request: Request,
    report_id: int,
    error: str = "",
    warning: str = "",
    admin: bool = Depends(admin_required),
):
    with db() as connection:
        report = connection.execute(
            "SELECT * FROM salary_reports WHERE id = ?", (report_id,)
        ).fetchone()
    if report is None:
        return RedirectResponse("/admin/reports", status_code=303)
    summary = json.loads(report["summary"]) if report["summary"] else build_summary_stub(report["month"])
    return render(
        request,
        "admin/report_view.html",
        report=report,
        summary=summary,
        error=error or None,
        warning=warning or None,
    )


def build_summary_stub(month: str) -> dict:
    return {"month": month, "rows": [], "totals": {}, "working_days": 0, "grace_days": 0}


@router.post("/reports/{report_id}/approve", response_class=HTMLResponse)
def report_approve(
    request: Request,
    report_id: int,
    admin: bool = Depends(admin_required),
):
    warning = ""
    with db() as connection:
        try:
            result = approve_and_send(connection, report_id)
            warning = " ".join(result.get("warnings", []))
        except Exception as exc:  # noqa: BLE001 - surface any delivery/config error to admin
            report = connection.execute(
                "SELECT * FROM salary_reports WHERE id = ?", (report_id,)
            ).fetchone()
            summary = json.loads(report["summary"]) if report and report["summary"] else {}
            return render(
                request,
                "admin/report_view.html",
                report=report,
                summary=summary,
                error=f"Could not send: {exc}",
                warning=None,
            )
    target = f"/admin/reports/{report_id}"
    if warning:
        target += f"?warning={quote(warning)}"
    return RedirectResponse(target, status_code=303)


@router.get("/reports/{report_id}/download/{kind}")
def report_download(report_id: int, kind: str, admin: bool = Depends(admin_required)):
    with db() as connection:
        report = connection.execute(
            "SELECT * FROM salary_reports WHERE id = ?", (report_id,)
        ).fetchone()
    if report is None or kind not in ("pdf", "csv"):
        return RedirectResponse("/admin/reports", status_code=303)
    raw_path = report["pdf_path"] if kind == "pdf" else report["csv_path"]
    if not raw_path:
        return RedirectResponse("/admin/reports", status_code=303)
    stored = Path(raw_path)
    reports_root = Path(REPORTS_DIR).resolve()
    try:
        stored = stored.resolve()
        stored.relative_to(reports_root)
    except (ValueError, OSError):
        return RedirectResponse("/admin/reports", status_code=303)
    if not stored.exists():
        return RedirectResponse("/admin/reports", status_code=303)
    return FileResponse(
        stored,
        media_type="application/pdf" if kind == "pdf" else "text/csv",
        filename=stored.name,
    )


# ---------------------------------------------------------------------------
# Settings / audit
# ---------------------------------------------------------------------------


@router.get("/settings", response_class=HTMLResponse)
def settings(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        values = {
            "grace_days": get_setting(connection, "grace_days", "3"),
            "confidence_threshold": get_setting(connection, "confidence_threshold", "0.35"),
            "late_half_day_hours": get_setting(connection, "late_half_day_hours", "4"),
        }
    return render(
        request,
        "admin/settings.html",
        values=values,
        config_status={
            "face_mode": FACE_MODE,
            "timezone": APP_TZ_NAME,
            "smtp": bool(SMTP_HOST and SMTP_TO),
            "discord": bool(DISCORD_WEBHOOK_URL),
        },
    )


@router.post("/settings")
def settings_save(
    grace_days: str = Form(...),
    confidence_threshold: str = Form(...),
    late_half_day_hours: str = Form(...),
    admin: bool = Depends(admin_required),
):
    with db() as connection:
        threshold = min(1.0, max(0.0, as_float(confidence_threshold, 0.35)))
        set_setting(connection, "grace_days", str(max(0, as_int(grace_days, 3))))
        set_setting(connection, "confidence_threshold", str(threshold))
        set_setting(connection, "late_half_day_hours", str(max(0, as_float(late_half_day_hours, 4))))
        audit(connection, "settings_update", "grace/confidence/late threshold")
    return RedirectResponse("/admin/settings", status_code=303)


@router.get("/audit", response_class=HTMLResponse)
def audit_log(request: Request, admin: bool = Depends(admin_required)):
    with db() as connection:
        rows = connection.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 200").fetchall()
    return render(request, "admin/audit.html", rows=rows)
