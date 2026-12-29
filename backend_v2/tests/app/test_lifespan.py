"""验证应用启停、健康检查和日志持久化。"""

import asyncio
import sqlite3
from contextlib import closing

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app import assembly, main
from app.routes import system
from infrastructure.sqlite import SQLiteDatabase


async def test_lifespan_opens_stores_and_persists_request_log(settings, monkeypatch):
    monkeypatch.setattr(main, "settings", settings)

    async with main.app.router.lifespan_context(main.app):
        container = main.app.state.container
        database, qdrant = container.database, container.qdrant
        assert database.path == settings.database_path
        assert settings.database_path.is_file()
        assert settings.qdrant_path.is_dir()
        async with database.db_session() as session:
            assert await session.scalar(text("SELECT 1")) == 1
        assert (await qdrant.get_collections()).collections == []
        async with AsyncClient(transport=ASGITransport(app=main.asgi_app), base_url="http://test") as client:
            response = await client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        assert response.json()["backend_version"] == 2

    assert not hasattr(main.app.state, "container")
    with pytest.raises(RuntimeError, match="已关闭"):
        async with database.db_session():
            pytest.fail("应用关闭后仍能创建会话。")
    with pytest.raises(RuntimeError, match="closed"):
        await qdrant.get_collections()
    with closing(sqlite3.connect(settings.log_database_path)) as connection:
        record = connection.execute(
            "SELECT route, status_code, duration_ms FROM logs WHERE http_request_id = ?",
            (response.headers["X-Request-ID"],),
        ).fetchone()
        assert record[:2] == ("/health", 200)
        assert record[2] >= 0
        assert connection.execute(
            "SELECT COUNT(*) FROM logs WHERE message = 'application_stopped'"
        ).fetchone() == (1,)


async def test_health_times_out_and_cancels_slow_probe(settings, monkeypatch):
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(system, "HEALTH_TIMEOUT_SECONDS", 0.1)
    cancelled = asyncio.Event()

    async def slow_probe():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with main.app.router.lifespan_context(main.app):
        monkeypatch.setattr(main.app.state.container.qdrant, "get_collections", slow_probe)
        async with AsyncClient(transport=ASGITransport(app=main.asgi_app), base_url="http://test") as client:
            response = await asyncio.wait_for(client.get("/health"), timeout=1.0)

    assert response.status_code == 503
    assert response.json()["detail"] == "健康检查超时。"
    # 取消是下一轮事件循环才真正跑进 finally 的，等它发生，别要求同步完成。
    await asyncio.wait_for(cancelled.wait(), timeout=1.0)


async def test_data_directory_lock_precedes_resource_open(settings):
    another_config = settings.model_copy(update={"db_name": "other.sqlite3"})

    async with assembly.open_resources(settings):
        with pytest.raises(RuntimeError, match="数据目录已被其他后端占用"):
            async with assembly.open_resources(another_config):
                pytest.fail("同一数据目录被两个应用实例同时使用。")
        assert not another_config.database_path.exists()

    async with assembly.open_resources(another_config):
        assert another_config.database_path.is_file()


async def test_lifespan_closes_database_after_startup_failure(settings, monkeypatch):
    open_database = SQLiteDatabase.open
    database = None

    async def fail_after_open(instance):
        nonlocal database
        database = instance
        await open_database(instance)
        raise RuntimeError("startup probe failed")

    monkeypatch.setattr(SQLiteDatabase, "open", fail_after_open)
    monkeypatch.setattr(main, "settings", settings)
    application = FastAPI(lifespan=main.lifespan)

    with pytest.raises(RuntimeError, match="startup probe failed"):
        async with application.router.lifespan_context(application):
            pytest.fail("启动失败后仍进入了应用生命周期。")

    assert database is not None
    with pytest.raises(RuntimeError, match="已关闭"):
        async with database.db_session():
            pytest.fail("启动失败后连接池仍可使用。")
    with closing(sqlite3.connect(settings.log_database_path)) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM logs WHERE message LIKE 'application_start_failed%'"
        ).fetchone() == (1,)
