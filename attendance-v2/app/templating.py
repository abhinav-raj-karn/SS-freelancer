"""Shared Jinja environment and display filters."""

from __future__ import annotations

from fastapi.templating import Jinja2Templates

from .config import BASE_DIR
from .utils import parse_iso

templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))


def _format_local(value, pattern: str) -> str:
    moment = parse_iso(value) if isinstance(value, str) else value
    if moment is None:
        return "—"
    return moment.strftime(pattern)


def localtime(value) -> str:
    return _format_local(value, "%d %b %Y, %I:%M %p")


def timeonly(value) -> str:
    return _format_local(value, "%I:%M %p")


def dateonly(value) -> str:
    return _format_local(value, "%d %b %Y")


templates.env.filters["localtime"] = localtime
templates.env.filters["timeonly"] = timeonly
templates.env.filters["dateonly"] = dateonly
