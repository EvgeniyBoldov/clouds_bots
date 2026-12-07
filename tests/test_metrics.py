from uuid import uuid4

import httpx
import pytest
from prometheus_client import REGISTRY
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main
from gateway.backend import http_activity, metrics
from gateway.backend.models import Base, Job


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


async def test_metrics_reports_pending_job_count(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'metrics.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "admin_token", "metrics-admin")
    monkeypatch.setattr(main.settings, "metrics_token", "metrics-scraper")

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            bot_id, chat_id = uuid4(), uuid4()
            session.add_all([
                Job(bot_id=bot_id, chat_id=chat_id, payload={"kind": "notification"}, status="pending"),
                Job(bot_id=bot_id, chat_id=chat_id, payload={"kind": "notification"}, status="pending"),
                Job(bot_id=bot_id, chat_id=chat_id, payload={"kind": "notification"}, status="completed"),
            ])

        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/metrics")).status_code == 401
            response = await client.get("/metrics", headers={"X-Admin-Token": "metrics-admin"})
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/plain")
            assert "gateway_pending_jobs 2" in response.text
            assert 'gateway_queue_items{queue="jobs",status="pending"} 2.0' in response.text
            assert 'gateway_queue_items{queue="jobs",status="completed"} 1.0' in response.text

            scraper = await client.get("/metrics", headers={"X-Metrics-Token": "metrics-scraper"})
            assert scraper.status_code == 200
            assert "gateway_pending_jobs 2" in scraper.text
    finally:
        await engine.dispose()


async def test_observe_http_updates_prometheus_samples():
    before_count = REGISTRY.get_sample_value(
        "gateway_http_requests_total", {"service": "unit-test", "method": "GET", "outcome": "204"},
    ) or 0
    before_duration = REGISTRY.get_sample_value(
        "gateway_http_request_duration_seconds_count", {"service": "unit-test", "method": "GET"},
    ) or 0

    async def response():
        return httpx.Response(204)

    result = await http_activity.observe_http("unit-test", "GET", "route", response())
    assert result.status_code == 204
    assert REGISTRY.get_sample_value(
        "gateway_http_requests_total", {"service": "unit-test", "method": "GET", "outcome": "204"},
    ) == before_count + 1
    assert REGISTRY.get_sample_value(
        "gateway_http_request_duration_seconds_count", {"service": "unit-test", "method": "GET"},
    ) == before_duration + 1


@pytest.mark.parametrize("reason", ["unit-test-reason"])
def test_ingress_drop_and_worker_metrics(reason):
    before = REGISTRY.get_sample_value(
        "gateway_ingress_dropped_total", {"reason": reason},
    ) or 0
    metrics.ingress_dropped(reason)
    assert REGISTRY.get_sample_value(
        "gateway_ingress_dropped_total", {"reason": reason},
    ) == before + 1
    metrics.heartbeat("unit-test-worker")
    assert REGISTRY.get_sample_value(
        "gateway_worker_last_heartbeat_timestamp_seconds", {"worker": "unit-test-worker"},
    ) is not None
    before_restarts = REGISTRY.get_sample_value(
        "gateway_worker_restarts_total", {"worker": "unit-test-worker"},
    ) or 0
    metrics.worker_restarted("unit-test-worker")
    assert REGISTRY.get_sample_value(
        "gateway_worker_restarts_total", {"worker": "unit-test-worker"},
    ) == before_restarts + 1
