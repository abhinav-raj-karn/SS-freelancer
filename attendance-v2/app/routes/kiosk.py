"""Kiosk page and check-in/out API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse

from ..config import APP_TZ, CAPTURE_FRAMES, COMPANY_NAME, COUNTDOWN_SECONDS, REVIEW_DIR
from ..db import db, get_setting
from ..face_service import get_face_service
from ..services.attendance import recompute_for, resolve_context
from ..templating import templates
from ..utils import iso, now_local, now_utc, parse_iso

router = APIRouter()

MAX_FRAME_BYTES = 8 * 1024 * 1024


async def _read_images(frames: list[UploadFile] | None) -> list[bytes]:
    images = []
    for frame in (frames or [])[:10]:
        data = await frame.read()
        if data and len(data) <= MAX_FRAME_BYTES:
            images.append(data)
    return images


def _record_event(connection, employee, action: str, confidence: float, note: str) -> dict:
    moment = now_local()
    shift, work_date = resolve_context(connection, moment, employee)
    event_time = iso(now_utc())
    cursor = connection.execute(
        "INSERT INTO attendance_events"
        "(employee_id, event_type, ts, work_date, shift_id, confidence, status, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'matched', ?, ?)",
        (
            employee["id"],
            action,
            event_time,
            work_date.isoformat(),
            shift["id"] if shift else None,
            confidence,
            note,
            event_time,
        ),
    )
    recompute_for(connection, employee["id"], work_date)
    return {
        "status": "matched",
        "employee": employee["name"],
        "action": action,
        "work_date": work_date.isoformat(),
        "shift": shift["name"] if shift else "",
        "time": parse_iso(event_time).astimezone(APP_TZ).strftime("%d %b %Y, %I:%M %p"),
        "confidence": round(confidence, 3),
        "event_id": cursor.lastrowid,
    }


def _record_review(
    connection,
    action: str,
    note: str,
    confidence: float = 0.0,
    candidate=None,
    image: bytes | None = None,
    message: str = "Sent to the admin review queue.",
) -> dict:
    moment = now_local()
    shift, work_date = resolve_context(connection, moment, candidate)
    event_time = iso(now_utc())
    cursor = connection.execute(
        "INSERT INTO attendance_events"
        "(employee_id, event_type, ts, work_date, shift_id, confidence, status, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'review_needed', ?, ?)",
        (
            candidate["id"] if candidate else None,
            action,
            event_time,
            work_date.isoformat(),
            shift["id"] if shift else None,
            confidence,
            note,
            event_time,
        ),
    )
    event_id = cursor.lastrowid
    if image:
        # Keep one snapshot so the admin can identify the person. It is removed
        # as soon as the event is approved or rejected.
        path = REVIEW_DIR / f"{event_id}.jpg"
        try:
            path.write_bytes(image)
        except OSError:
            pass
        else:
            connection.execute(
                "UPDATE attendance_events SET image_path = ? WHERE id = ?",
                (path.name, event_id),
            )
    return {
        "status": "review",
        "message": message,
        "time": parse_iso(event_time).astimezone(APP_TZ).strftime("%d %b %Y, %I:%M %p"),
        "event_id": event_id,
    }


@router.get("/", response_class=HTMLResponse)
def kiosk_page(request: Request):
    with db() as connection:
        settings = {
            "countdown": COUNTDOWN_SECONDS,
            "frames": CAPTURE_FRAMES,
            "threshold": float(get_setting(connection, "confidence_threshold", "0.35")),
        }
    return templates.TemplateResponse(
        request,
        "kiosk.html",
        {"settings": settings, "company": COMPANY_NAME},
    )


@router.post("/api/capture")
async def capture(
    action: str = Form(...),
    frames: list[UploadFile] | None = File(None),
):
    if action not in ("check_in", "check_out"):
        return JSONResponse({"status": "error", "message": "Unknown action."}, status_code=400)

    images = await _read_images(frames)
    if not images:
        return JSONResponse(
            {"status": "error", "message": "No usable photo. Check the camera and try again."},
            status_code=400,
        )

    result = get_face_service().embed_frames(images)
    # Middle frame is usually the sharpest after the countdown.
    snapshot = images[len(images) // 2] if images else None
    with db() as connection:
        if not result["embedding"] or result["valid_frames"] < 2:
            return JSONResponse(
                _record_review(
                    connection,
                    action,
                    f"no_face ({result['valid_frames']}/{len(images)} frames)",
                    image=snapshot,
                )
            )

        occurrence = float(get_setting(connection, "confidence_threshold", "0.35"))
        candidates = connection.execute(
            "SELECT id, face_embedding FROM employees "
            "WHERE active = 1 AND face_embedding IS NOT NULL"
        ).fetchall()
        embedding = result["embedding"]
        employee_id, score = get_face_service().match(
            embedding, [(row["id"], row["face_embedding"]) for row in candidates]
        )
        if employee_id is None or score < occurrence:
            candidate = (
                connection.execute("SELECT * FROM employees WHERE id = ?", (employee_id,)).fetchone()
                if employee_id
                else None
            )
            note = f"low_confidence score={score:.3f}"
            return JSONResponse(
                _record_review(connection, action, note, score, candidate, image=snapshot)
            )

        employee = connection.execute(
            "SELECT * FROM employees WHERE id = ?", (employee_id,)
        ).fetchone()

        # Enforce one check-in and one check-out per person per work day.
        moment = now_local()
        _, work_date = resolve_context(connection, moment, employee)
        existing = connection.execute(
            "SELECT 1 FROM attendance_events WHERE employee_id = ? AND work_date = ? "
            "AND event_type = ? AND status IN ('matched','approved') LIMIT 1",
            (employee["id"], work_date.isoformat(), action),
        ).fetchone()
        if existing:
            note = f"duplicate_{action}"
            msg = "Already checked in for this shift/day. Sent for admin review." if action == "check_in" else "Already checked out for this shift/day. Sent for admin review."
            return JSONResponse(_record_review(connection, action, note, score, employee, image=snapshot, message=msg))

        return JSONResponse(_record_event(connection, employee, action, score, "face_match"))


@router.post("/api/pin")
async def pin_login(
    action: str = Form(...),
    pin: str = Form(""),
    frames: list[UploadFile] | None = File(None),
):
    if action not in ("check_in", "check_out"):
        return JSONResponse({"status": "error", "message": "Unknown action."}, status_code=400)
    pin = pin.strip()
    if not pin:
        return JSONResponse({"status": "error", "message": "Enter a PIN."}, status_code=400)

    images = await _read_images(frames)
    if not images:
        return JSONResponse(
            {"status": "error", "message": "A photo is required for PIN fallback. Check the camera and try again."},
            status_code=400,
        )
    snapshot = images[len(images) // 2]
    with db() as connection:
        employee = connection.execute(
            "SELECT * FROM employees WHERE active = 1 AND pin = ?", (pin,)
        ).fetchone()
        if employee is None:
            return JSONResponse(_record_review(connection, action, "invalid_pin", image=snapshot))

        # Same rule as face flow: only first check-in/out is accepted; repeats go to review.
        moment = now_local()
        _, work_date = resolve_context(connection, moment, employee)
        existing = connection.execute(
            "SELECT 1 FROM attendance_events WHERE employee_id = ? AND work_date = ? "
            "AND event_type = ? AND status IN ('matched','approved') LIMIT 1",
            (employee["id"], work_date.isoformat(), action),
        ).fetchone()
        if existing:
            note = f"duplicate_{action}_pin"
            msg = "Already checked in for this shift/day. Sent for admin review." if action == "check_in" else "Already checked out for this shift/day. Sent for admin review."
        else:
            note = "pin_fallback"
            msg = "Sent to the admin review queue."
        return JSONResponse(
            _record_review(
                connection, action, note, candidate=employee, image=snapshot, message=msg
            )
        )
