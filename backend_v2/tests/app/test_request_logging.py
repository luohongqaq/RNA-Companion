"""验证一次真实请求在日志库里留下可还原的链路。"""

import sqlite3
from contextlib import closing

from httpx import ASGITransport, AsyncClient

from app.main import app as application
from app.main import asgi_app
from features.settings import build_settings_service
from infrastructure.logging import persist_logs
from tests.support.app_container import stub_container


async def test_one_request_writes_root_service_and_read(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_bytes(b"RNA_REPLY_MODEL=file-model\n")
    # ASGITransport 不跑 lifespan，这里直接补齐路由需要的状态。
    application.state.container = stub_container(settings_service=build_settings_service(env_path))
    log_path = tmp_path / "logs.sqlite3"

    async with persist_logs(log_path, level="INFO", retention_days=30):
        async with AsyncClient(transport=ASGITransport(app=asgi_app), base_url="http://test") as client:
            response = await client.get("/api/v1/model-settings/reply")

    assert response.status_code == 200
    request_id = response.headers["x-request-id"]

    with closing(sqlite3.connect(log_path)) as connection:
        rows = connection.execute(
            "SELECT span_id, parent_id, operation, status FROM logs "
            "WHERE http_request_id = ? ORDER BY CAST(span_id AS INTEGER)",
            (request_id,),
        ).fetchall()

    root, service, read = rows
    assert [row[2] for row in rows] == [
        "GET /api/v1/model-settings/{purpose}",
        "settings.get",
        "settings.dotenv.read",
    ]
    assert service[1] == root[0]
    assert read[1] == service[0]
    assert [row[3] for row in rows] == ["ok", "ok", "ok"]
