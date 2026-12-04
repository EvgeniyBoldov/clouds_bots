"""Health checks, the admin UI bundle and Prometheus metrics."""
from pathlib import Path

from fastapi import APIRouter, Depends, Response
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy import func, select, text

from .. import db
from ..backend.http_activity import recent_http
from ..backend.models import Job
from ..security import authorized, authorized_metrics

router = APIRouter()

ADMIN_STATIC_DIR = Path(__file__).resolve().parents[1] / "frontend"


@router.get("/health/")
@router.get("/health")
async def health():
    return {"status": "ok"}


@router.get("/health/ready")
async def ready():
    async with db.engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    return {"status": "ok"}


@router.get("/", response_class=HTMLResponse)
async def admin_ui():
    return FileResponse(
        ADMIN_STATIC_DIR / "admin.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/static/admin.css")
async def admin_css():
    return FileResponse(
        ADMIN_STATIC_DIR / "admin.css",
        media_type="text/css",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/v1/admin/http-activity", dependencies=[Depends(authorized)])
async def http_activity(service: str | None = None, reference: str | None = None):
    return {"entries": recent_http(service, reference)}


@router.get("/static/admin.js")
async def admin_js():
    return FileResponse(
        ADMIN_STATIC_DIR / "admin.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/metrics", dependencies=[Depends(authorized_metrics)])
async def metrics():
    async with db.Session() as session:
        pending = await session.scalar(
            select(func.count()).select_from(Job).where(Job.status == "pending")
        )
    body = (
        "# HELP gateway_pending_jobs Number of queued jobs waiting for the worker.\n"
        "# TYPE gateway_pending_jobs gauge\n"
        f"gateway_pending_jobs {pending or 0}\n"
    )
    return Response(body, media_type="text/plain; version=0.0.4; charset=utf-8")
