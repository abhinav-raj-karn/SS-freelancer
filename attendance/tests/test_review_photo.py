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
