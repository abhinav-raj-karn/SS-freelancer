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
        # Half day (early checkout, but worked >= 4h)
        connection.execute(
            "INSERT INTO attendance_events(employee_id,event_type,ts,work_date,shift_id,confidence,status,created_at) "
            "VALUES (?,?,?,?,?,0.9,'matched',?)",
            (employee_id, "check_in", iso(datetime(2026, 11, 3, 9, 0, tzinfo=APP_TZ)), "2026-11-03", 1, iso(datetime(2026, 11, 3, 9, 0, tzinfo=APP_TZ))),
        )
        connection.execute(
            "INSERT INTO attendance_events(employee_id,event_type,ts,work_date,shift_id,confidence,status,created_at) "
            "VALUES (?,?,?,?,?,0.9,'matched',?)",
            (employee_id, "check_out", iso(datetime(2026, 11, 3, 15, 30, tzinfo=APP_TZ)), "2026-11-03", 1, iso(datetime(2026, 11, 3, 15, 30, tzinfo=APP_TZ))),
        )

    resp = app_client.get(f"/admin/employees/{employee_id}?month=2026-11")
    assert resp.status_code == 200
    html = resp.text
    assert "Cal User" in html
    assert "Present" in html
    assert "Half day" in html
    assert "Absent" in html  # other working days with no events become absent (past month)
    assert "Attendance calendar" in html


def test_paid_holiday_work_creates_pending_overtime(app_client):
    from app import db as db_module
    from app.config import APP_TZ
    from app.services.attendance import recompute_for
    from app.utils import iso

    _login(app_client)
    with db_module.db() as connection:
        cursor = connection.execute(
            "INSERT INTO employees(name, created_at, active, default_shift_id) VALUES ('Holiday User', ?, 1, 1)",
            (iso(datetime(2026, 1, 1, tzinfo=APP_TZ)),),
        )
        employee_id = cursor.lastrowid
        connection.execute("INSERT INTO holidays(work_date, name, paid) VALUES ('2026-11-10', 'Festival', 1)")
        # Worked on paid holiday
        for t, typ in [("2026-11-10T09:00:00+05:30", "check_in"), ("2026-11-10T18:00:00+05:30", "check_out")]:
            dt = datetime.fromisoformat(t)
            connection.execute(
                "INSERT INTO attendance_events(employee_id,event_type,ts,work_date,shift_id,confidence,status,created_at) "
                "VALUES (?,?,?,?,?,0.9,'matched',?)",
                (employee_id, typ, iso(dt), "2026-11-10", 1, iso(dt)),
            )
        recompute_for(connection, employee_id, __import__('datetime').date(2026, 11, 10))

        row = connection.execute(
            "SELECT * FROM overtime_entries WHERE employee_id=? AND work_date='2026-11-10'", (employee_id,)
        ).fetchone()
        assert row is not None
        assert row["status"] == "pending"
        assert row["minutes"] == 540  # 09:00-18:00
        assert "paid holiday" in (row["note"] or "").lower()

        daily = connection.execute(
            "SELECT * FROM daily_attendance WHERE employee_id=? AND work_date='2026-11-10'", (employee_id,)
        ).fetchone()
        assert daily["computed_status"] == "present"


def test_duplicate_checkin_goes_to_review(app_client, monkeypatch):
    from app import db as db_module
    from app.face_service import get_face_service
    from app.utils import iso, now_utc

    _login(app_client)
    with db_module.db() as connection:
        cursor = connection.execute(
            "INSERT INTO employees(name, created_at, active, default_shift_id) VALUES ('Dup User', ?, 1, 1)",
            (iso(now_utc()),),
        )
        employee_id = cursor.lastrowid

    class FakeFace:
        def embed_frames(self, images):
            return {"embedding": b"emb", "valid_frames": len(images)}

        def match(self, embedding, candidates):
            return (employee_id, 0.99)

    monkeypatch.setattr("app.routes.kiosk.get_face_service", lambda: FakeFace())

    files = [("frames", (f"frame-{i}.jpg", b"img", "image/jpeg")) for i in range(5)]
    r1 = app_client.post("/api/capture", data={"action": "check_in"}, files=files)
    assert r1.status_code == 200
    assert r1.json()["status"] == "matched"

    files2 = [("frames", (f"frame-{i}.jpg", b"img2", "image/jpeg")) for i in range(5)]
    r2 = app_client.post("/api/capture", data={"action": "check_in"}, files=files2)
    assert r2.status_code == 200
    payload = r2.json()
    assert payload["status"] == "review"
    assert "already checked in" in payload["message"].lower()

    with db_module.db() as connection:
        rows = connection.execute(
            "SELECT status, note FROM attendance_events WHERE employee_id=? AND event_type='check_in' ORDER BY id",
            (employee_id,),
        ).fetchall()
        assert len(rows) == 2
        assert rows[0]["status"] == "matched"
        assert rows[1]["status"] == "review_needed"
        assert rows[1]["note"] == "duplicate_check_in"


def test_early_checkout_rules(app_client):
    """Early checkout: within grace = present; before grace = half day; <4h worked = absent."""
    from app import db as db_module
    from app.config import APP_TZ
    from app.services.attendance import recompute_for
    from app.utils import iso

    _login(app_client)
    with db_module.db() as connection:
        cursor = connection.execute(
            "INSERT INTO employees(name, created_at, active, default_shift_id) VALUES ('Early User', ?, 1, 1)",
            (iso(datetime(2026, 1, 1, tzinfo=APP_TZ)),),
        )
        employee_id = cursor.lastrowid

        def set_day(d, in_h, in_m, out_h, out_m):
            connection.execute("DELETE FROM attendance_events WHERE employee_id=? AND work_date=?", (employee_id, d))
            connection.execute("DELETE FROM daily_attendance WHERE employee_id=? AND work_date=?", (employee_id, d))
            for (hh, mm, typ) in [(in_h, in_m, "check_in"), (out_h, out_m, "check_out")]:
                dt = datetime(2026, 11, int(d[-2:]), hh, mm, tzinfo=APP_TZ)
                connection.execute(
                    "INSERT INTO attendance_events(employee_id,event_type,ts,work_date,shift_id,confidence,status,created_at) "
                    "VALUES (?,?,?,?,?,0.9,'matched',?)",
                    (employee_id, typ, iso(dt), d, 1, iso(dt)),
                )
            recompute_for(connection, employee_id, __import__('datetime').date(2026, 11, int(d[-2:])))

        # 2026-11-02: checkout 25 min before 17:00 (within 30 min grace) => present
        set_day("2026-11-02", 9, 0, 16, 35)
        row = connection.execute("SELECT computed_status, flags FROM daily_attendance WHERE employee_id=? AND work_date='2026-11-02'", (employee_id,)).fetchone()
        assert row["computed_status"] == "present"
        assert "early_checkout" not in (row["flags"] or "")

        # 2026-11-04: checkout 60 min before end (early) but worked 7h => half day
        set_day("2026-11-04", 9, 0, 16, 0)
        row = connection.execute("SELECT computed_status, flags FROM daily_attendance WHERE employee_id=? AND work_date='2026-11-04'", (employee_id,)).fetchone()
        assert row["computed_status"] == "half_day"
        assert "early_checkout" in (row["flags"] or "")

        # 2026-11-06: worked only 3 hours (<4h) => absent
        set_day("2026-11-06", 9, 0, 12, 0)
        row = connection.execute("SELECT computed_status, flags, absence_units FROM daily_attendance WHERE employee_id=? AND work_date='2026-11-06'", (employee_id,)).fetchone()
        assert row["computed_status"] == "absent"
        assert row["absence_units"] == 1.0
        assert "worked_lt_4h" in (row["flags"] or "")
