"""FastAPI entrypoint. Mounts kiosk and admin routes, initializes the DB."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from .db import init_db
from .routes import admin, kiosk


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="Attendance", lifespan=lifespan)
app.include_router(kiosk.router)
app.include_router(admin.router)


@app.get("/health")
def health():
    return {"ok": True}
