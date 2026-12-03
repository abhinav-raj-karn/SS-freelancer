"""SQLite storage. One file, easy to back up and move between systems."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from .config import DB_PATH
from .utils import iso, now_utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS shifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    crosses_midnight INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS employees (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    code TEXT UNIQUE,
    email TEXT,
    default_shift_id INTEGER REFERENCES shifts(id),
    monthly_salary REAL NOT NULL DEFAULT 0,
    pin TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    face_embedding BLOB,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shift_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    work_date TEXT NOT NULL,
    shift_id INTEGER NOT NULL REFERENCES shifts(id),
    UNIQUE(employee_id, work_date)
);

CREATE TABLE IF NOT EXISTS attendance_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER REFERENCES employees(id),
    event_type TEXT NOT NULL,
    ts TEXT NOT NULL,
    work_date TEXT NOT NULL,
    shift_id INTEGER REFERENCES shifts(id),
    confidence REAL,
    status TEXT NOT NULL,
    note TEXT,
    image_path TEXT,
    reviewed_by TEXT,
    reviewed_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_attendance (
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    work_date TEXT NOT NULL,
    shift_id INTEGER REFERENCES shifts(id),
    scheduled_in TEXT,
    scheduled_out TEXT,
    actual_in TEXT,
    actual_out TEXT,
    computed_status TEXT NOT NULL,
    absence_units REAL NOT NULL DEFAULT 0,
    manual_status TEXT,
    manual_note TEXT,
    flags TEXT,
    event_ids TEXT,
    PRIMARY KEY (employee_id, work_date)
);

CREATE TABLE IF NOT EXISTS overtime_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    work_date TEXT NOT NULL,
    hours REAL NOT NULL,
    rate REAL NOT NULL DEFAULT 0,
    note TEXT
);

CREATE TABLE IF NOT EXISTS holidays (
    work_date TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    paid INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS salary_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    month TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT,
    pdf_path TEXT,
    csv_path TEXT,
    created_at TEXT NOT NULL,
    approved_at TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_events_work_date ON attendance_events(work_date);
CREATE INDEX IF NOT EXISTS idx_events_employee ON attendance_events(employee_id);
CREATE INDEX IF NOT EXISTS idx_daily_date ON daily_attendance(work_date);
"""

DEFAULT_SETTINGS = {
    "grace_days": "3",
    "confidence_threshold": "0.35",
    "late_half_day_hours": "4",
}

# Example timings only. Edit them in Admin -> Shifts once you have the sheet.
DEFAULT_SHIFTS = [
    ("Morning", "09:00", "17:00", 0),
    ("Afternoon", "14:00", "22:00", 0),
    ("Night", "22:00", "06:00", 1),
]


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_db() -> None:
    with db() as connection:
        connection.executescript(SCHEMA)
        # Lightweight migration for databases created before review snapshots.
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(attendance_events)")
        }
        if "image_path" not in columns:
            connection.execute("ALTER TABLE attendance_events ADD COLUMN image_path TEXT")
        for name, start, end, crosses in DEFAULT_SHIFTS:
            connection.execute(
                "INSERT OR IGNORE INTO shifts(name, start_time, end_time, crosses_midnight) "
                "VALUES (?, ?, ?, ?)",
                (name, start, end, crosses),
            )
        for key, value in DEFAULT_SETTINGS.items():
            connection.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (key, value)
            )


def get_setting(connection: sqlite3.Connection, key: str, default: str = "") -> str:
    row = connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def audit(connection: sqlite3.Connection, action: str, detail: str = "", actor: str = "admin") -> None:
    connection.execute(
        "INSERT INTO audit_log(ts, actor, action, detail) VALUES (?, ?, ?, ?)",
        (iso(now_utc()), actor, action, detail),
    )
