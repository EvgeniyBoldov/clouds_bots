"""Health checks, the admin UI bundle and Prometheus metrics."""
from pathlib import Path

from fastapi import APIRouter, Depends, Response
from fastapi.responses import FileResponse, HTMLResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import func, select, text

from .. import db
from ..backend import metrics as gateway_metrics
from ..backend.http_activity import recent_http
from ..backend.models import AgentAction, AgentEvent, AgentTask, Job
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
        job_counts = (await session.execute(
            select(Job.status, func.count()).group_by(Job.status)
        )).all()
        event_counts = (await session.execute(
            select(AgentEvent.status, func.count()).group_by(AgentEvent.status)
        )).all()
        action_counts = (await session.execute(
            select(AgentAction.status, func.count()).group_by(AgentAction.status)
        )).all()
        task_counts = (await session.execute(
            select(AgentTask.status, func.count()).group_by(AgentTask.status)
        )).all()
    gateway_metrics.PENDING_JOBS.set(dict(job_counts).get("pending", 0))
    gateway_metrics.QUEUE_ITEMS.clear()
    for queue, rows in (
        ("jobs", job_counts),
        ("agent_events", event_counts),
        ("agent_actions", action_counts),
        ("agent_tasks", task_counts),
    ):
        for status, count in rows:
            gateway_metrics.QUEUE_ITEMS.labels(queue=queue, status=status).set(count)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
