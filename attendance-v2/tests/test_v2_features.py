from datetime import datetime

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    from app import auth, config, db, face_service
    from app.routes import admin as admin_routes
    from app.routes import kiosk as kiosk_routes

    data_dir = tmp_path / "data"
    review_dir = data_dir / "review"
    review_dir.mkdir(parents=True)

    monkeypatch.setattr(db, "DB_PATH", data_dir / "attendance.db")
    monkeypatch.setattr(config, "FACE_MODE", "mock")
    monkeypatch.setattr(face_service, "_face_service", None)
    monkeypatch.setattr(kiosk_routes, "REVIEW_DIR", review_dir)
    monkeypatch.setattr(admin_routes, "REVIEW_DIR", review_dir)
    monkeypatch.setattr(auth, "ADMIN_PASSWORD", "testpass")

    from app.main import app

    with TestClient(app) as client:
        yield client


def _login(client):
    response = client.post(
        "/admin/login",
        data={"password": "testpass", "next": "/admin"},
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_overtime_requires_approval_and_export_has_no_money(app_client):
    from app import db as db_module
    from app.utils import iso, now_utc

    _login(app_client)
    with db_module.db() as connection:
        cursor = connection.execute(
            "INSERT INTO employees(name, created_at, active) VALUES ('OT User', ?, 1)",
            (iso(now_utc()),),
        )
        employee_id = cursor.lastrowid

    # Add pending overtime (timed)
    resp = app_client.post(
        "/admin/overtime",
        data={
            "employee_id": str(employee_id),
            "work_date": "2026-11-10",
            "start_time": "18:00",
            "end_time": "20:30",
            "note": "stock count",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    with db_module.db() as connection:
        row = connection.execute("SELECT * FROM overtime_entries").fetchone()
        assert row["status"] == "pending"
        assert row["minutes"] == 150
        assert row["start_time"] == "18:00"
        assert row["end_time"] == "20:30"
        entry_id = row["id"]

    # Pending OT must NOT be counted in export
    export_pending = app_client.get("/admin/export/download?month=2026-11")
    assert export_pending.status_code == 200
    assert "text/csv" in export_pending.headers["content-type"]
    body = export_pending.text
    assert "approved_overtime_minutes" in body
    assert "monthly_salary" not in body.lower()
    assert "net_salary" not in body.lower()
    assert "deduction" not in body.lower()
    # row should show 0 approved minutes
    assert "OT User" in body
    lines = [l for l in body.splitlines() if l.startswith("OT User")]
    assert lines and lines[0].endswith(",0,0m") or ",0,0m" in lines[0]

    # Approve it
    approve = app_client.post(
        f"/admin/overtime/{entry_id}/approve",
        data={"month": "2026-11"},
        follow_redirects=False,
    )
    assert approve.status_code == 303

    export_approved = app_client.get("/admin/export/download?month=2026-11")
    body2 = export_approved.text
    lines2 = [l for l in body2.splitlines() if l.startswith("OT User")]
    assert lines2
    assert ",150,2h 30m" in lines2[0]


def test_employee_profile_calendar_shows_statuses(app_client):
    from app import db as db_module
    from app.config import APP_TZ
    from app.utils import iso

    _login(app_client)
    with db_module.db() as connection:
        cursor = connection.execute(
            "INSERT INTO employees(name, created_at, active, default_shift_id) VALUES ('Cal User', ?, 1, 1)",
            (iso(datetime(2026, 1, 1, tzinfo=APP_TZ)),),
        )
        employee_id = cursor.lastrowid
        # Present day (on time)
        connection.execute(
            "INSERT INTO attendance_events(employee_id,event_type,ts,work_date,shift_id,confidence,status,created_at) "
            "VALUES (?,?,?,?,?,0.9,'matched',?)",
            (employee_id, "check_in", iso(datetime(2026, 11, 2, 8, 55, tzinfo=APP_TZ)), "2026-11-02", 1, iso(datetime(2026, 11, 2, 8, 55, tzinfo=APP_TZ))),
        )
        connection.execute(
            "INSERT INTO attendance_events(employee_id,event_type,ts,work_date,shift_id,confidence,status,created_at) "
            "VALUES (?,?,?,?,?,0.9,'matched',?)",
            (employee_id, "check_out", iso(datetime(2026, 11, 2, 17, 5, tzinfo=APP_TZ)), "2026-11-02", 1, iso(datetime(2026, 11, 2, 17, 5, tzinfo=APP_TZ))),
        )
        # Half day (late > 4h)
        connection.execute(
            "INSERT INTO attendance_events(employee_id,event_type,ts,work_date,shift_id,confidence,status,created_at) "
            "VALUES (?,?,?,?,?,0.9,'matched',?)",
            (employee_id, "check_in", iso(datetime(2026, 11, 3, 14, 30, tzinfo=APP_TZ)), "2026-11-03", 1, iso(datetime(2026, 11, 3, 14, 30, tzinfo=APP_TZ))),
        )
        connection.execute(
            "INSERT INTO attendance_events(employee_id,event_type,ts,work_date,shift_id,confidence,status,created_at) "
            "VALUES (?,?,?,?,?,0.9,'matched',?)",
            (employee_id, "check_out", iso(datetime(2026, 11, 3, 17, 10, tzinfo=APP_TZ)), "2026-11-03", 1, iso(datetime(2026, 11, 3, 17, 10, tzinfo=APP_TZ))),
        )

    resp = app_client.get(f"/admin/employees/{employee_id}?month=2026-11")
    assert resp.status_code == 200
    html = resp.text
    assert "Cal User" in html
    assert "Present" in html
    assert "Half day" in html
    assert "Absent" in html  # other working days with no events become absent (past month)
    assert "Attendance calendar" in html
