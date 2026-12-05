"""Single-admin session using a signed cookie."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from itsdangerous import BadSignature, URLSafeSerializer

from .config import ADMIN_PASSWORD, SESSION_SECRET

serializer = URLSafeSerializer(SESSION_SECRET, salt="attendance-admin")
COOKIE_NAME = "attendance_admin"


def is_admin(request: Request) -> bool:
    cookie = request.cookies.get(COOKIE_NAME)
    if not cookie:
        return False
    try:
        return serializer.loads(cookie) == {"admin": True}
    except BadSignature:
        return False


def login_response(next_url: str = "/admin") -> RedirectResponse:
    target = next_url if next_url.startswith("/admin") else "/admin"
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        serializer.dumps({"admin": True}),
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 12,
    )
    return response


def logout_response() -> RedirectResponse:
    response = RedirectResponse("/admin/login", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response


def admin_required(request: Request) -> bool:
    if is_admin(request):
        return True
    target = quote(request.url.path, safe="")
    raise HTTPException(status_code=307, headers={"Location": f"/admin/login?next={target}"})


def check_password(password: str) -> bool:
    return password == ADMIN_PASSWORD
