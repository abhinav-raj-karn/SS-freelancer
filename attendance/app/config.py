"""Configuration loaded from environment variables.

All runtime state lives in DATA_DIR so the whole app can be moved to another
machine by copying the project plus that folder.
"""

from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent.parent

# Docker Compose supplies env_file values directly. When running the app
# directly (scripts/dev.sh, uvicorn), load the same .env so behaviour matches.
try:
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")
except ImportError:  # python-dotenv is optional in minimal environments
    pass

DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data"))).expanduser().resolve()
DB_PATH = DATA_DIR / "attendance.db"
REPORTS_DIR = DATA_DIR / "reports"
BACKUPS_DIR = DATA_DIR / "backups"
MODELS_DIR = DATA_DIR / "models"
REVIEW_DIR = DATA_DIR / "review"

for _directory in (DATA_DIR, REPORTS_DIR, BACKUPS_DIR, MODELS_DIR, REVIEW_DIR):
    _directory.mkdir(parents=True, exist_ok=True)

COMPANY_NAME = os.getenv("COMPANY_NAME", "SS Freelancer")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "changeme")
SESSION_SECRET = os.getenv("SESSION_SECRET", "dev-only-change-this-secret")

APP_TZ_NAME = os.getenv("APP_TZ", "UTC")
try:
    APP_TZ = ZoneInfo(APP_TZ_NAME)
except Exception:  # pragma: no cover - invalid env should not crash import
    APP_TZ = ZoneInfo("UTC")

# "real" uses insightface, "mock" generates deterministic embeddings so the
# whole app can be exercised without a webcam or a model download.
FACE_MODE = os.getenv("FACE_MODE", "real").lower()

SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USER or "attendance@example.com")
SMTP_TO = os.getenv("SMTP_TO", "")
SMTP_TLS = os.getenv("SMTP_TLS", "starttls").lower()  # starttls | ssl | none

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

COUNTDOWN_SECONDS = int(os.getenv("COUNTDOWN_SECONDS", "3"))
CAPTURE_FRAMES = int(os.getenv("CAPTURE_FRAMES", "5"))
