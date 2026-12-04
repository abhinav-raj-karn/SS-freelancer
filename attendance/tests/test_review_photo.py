from pathlib import Path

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


def test_review_capture_shows_photo_then_deletes_it(app_client, tmp_path):
    login = app_client.post(
        "/admin/login",
        data={"password": "testpass", "next": "/admin"},
        follow_redirects=False,
    )
    assert login.status_code == 303

    files = [
        ("frames", (f"frame-{index}.jpg", b"review-bytes", "image/jpeg"))
        for index in range(5)
    ]
    response = app_client.post("/api/capture", data={"action": "check_in"}, files=files)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "review"
    event_id = payload["event_id"]

    queue = app_client.get("/admin/review")
    assert queue.status_code == 200
    assert f"/admin/review/{event_id}/photo" in queue.text

    photo = app_client.get(f"/admin/review/{event_id}/photo")
    assert photo.status_code == 200
    assert photo.content == b"review-bytes"

    snapshot = tmp_path / "data" / "review" / f"{event_id}.jpg"
    assert snapshot.is_file()

    resolved = app_client.post(
        f"/admin/review/{event_id}",
        data={"decision": "reject", "note": "test review"},
        follow_redirects=False,
    )
    assert resolved.status_code == 303
    assert not snapshot.exists()
    assert app_client.get(f"/admin/review/{event_id}/photo").status_code == 404


def test_pin_fallback_waits_for_admin_approval(app_client, tmp_path):
    from app import db as db_module
    from app.utils import iso, now_utc

    login = app_client.post(
        "/admin/login",
        data={"password": "testpass", "next": "/admin"},
        follow_redirects=False,
    )
    assert login.status_code == 303

    with db_module.db() as connection:
        cursor = connection.execute(
            "INSERT INTO employees(name, monthly_salary, pin, created_at) "
            "VALUES ('Pin Tester', 10000, '4321', ?)",
            (iso(now_utc()),),
        )
        employee_id = cursor.lastrowid

    files = [
        ("frames", (f"frame-{index}.jpg", b"pin-snapshot", "image/jpeg"))
        for index in range(5)
    ]
    response = app_client.post(
        "/api/pin",
        data={"action": "check_in", "pin": "4321"},
        files=files,
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "review"
    event_id = payload["event_id"]

    with db_module.db() as connection:
        event = connection.execute(
            "SELECT * FROM attendance_events WHERE id = ?", (event_id,)
        ).fetchone()
        assert event["status"] == "review_needed"
        assert event["employee_id"] == employee_id
        assert event["note"] == "pin_fallback"
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM daily_attendance WHERE employee_id = ? AND work_date = ?",
                (employee_id, event["work_date"]),
            ).fetchone()[0]
            == 0
        )

    snapshot = tmp_path / "data" / "review" / f"{event_id}.jpg"
    assert snapshot.is_file()
    photo = app_client.get(f"/admin/review/{event_id}/photo")
    assert photo.status_code == 200
    assert photo.content == b"pin-snapshot"

    approved = app_client.post(
        f"/admin/review/{event_id}",
        data={"decision": "approve", "note": "verified photo"},
        follow_redirects=False,
    )
    assert approved.status_code == 303
    with db_module.db() as connection:
        event = connection.execute(
            "SELECT * FROM attendance_events WHERE id = ?", (event_id,)
        ).fetchone()
        assert event["status"] == "approved"
        assert event["image_path"] is None
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM daily_attendance WHERE employee_id = ? AND work_date = ?",
                (employee_id, event["work_date"]),
            ).fetchone()[0]
            == 1
        )
    assert not snapshot.exists()


def test_pin_fallback_requires_a_photo(app_client):
    from app import db as db_module
    from app.utils import iso, now_utc

    with db_module.db() as connection:
        connection.execute(
            "INSERT INTO employees(name, monthly_salary, pin, created_at) "
            "VALUES ('No Camera', 10000, '9876', ?)",
            (iso(now_utc()),),
        )

    response = app_client.post("/api/pin", data={"action": "check_in", "pin": "9876"})
    assert response.status_code == 400
    assert "photo is required" in response.json()["message"].lower()

    with db_module.db() as connection:
        assert connection.execute("SELECT COUNT(*) FROM attendance_events").fetchone()[0] == 0
