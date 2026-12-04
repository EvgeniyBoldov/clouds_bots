from uuid import uuid4

import httpx
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main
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

            scraper = await client.get("/metrics", headers={"X-Metrics-Token": "metrics-scraper"})
            assert scraper.status_code == 200
            assert "gateway_pending_jobs 2" in scraper.text
    finally:
        await engine.dispose()
