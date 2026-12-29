"""验证手动重试的 HTTP 接口：幂等与 404。"""

from sqlalchemy import text
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.jobs import JobCandidate
from tests.support.app_container import stub_container


async def fail_the_job(database, job_id):
    """把任务直接摆成终态失败，省掉真的跑三次失败。"""
    async with database.transaction() as session:
        await session.execute(
            text("UPDATE reply_jobs SET state = 'failed' WHERE job_id = :j"),
            {"j": job_id},
        )


async def test_retry_endpoint_is_idempotent(tmp_path):
    dispatched = []
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        app = create_app()
        app.state.container = stub_container(conversation_services=build_conversation_services(database, notify=dispatched.append))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            conversation_id = conversation.json()["conversation_id"]
            accepted = await client.post(
                f"/api/v1/conversations/{conversation_id}/messages",
                json={"request_id": "r1", "content": "在吗"},
            )
            await fail_the_job(database, accepted.json()["job_id"])
            dispatched.clear()  # 只统计重试触发的派发。

            first = await client.post(f"/api/v1/conversations/{conversation_id}/retry")
            assert dispatched == [JobCandidate(job_id=accepted.json()["job_id"], serial_key=conversation_id)]
            second = await client.post(f"/api/v1/conversations/{conversation_id}/retry")
            assert len(dispatched) == 1

    assert first.status_code == 200
    assert first.json() == {"retried": True, "job_id": accepted.json()["job_id"]}
    # 幂等：任务已经回到 ready，没有可重试的东西。
    assert second.status_code == 200
    assert second.json() == {"retried": False, "job_id": None}


async def test_retry_unknown_conversation_returns_404(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        app = create_app()
        app.state.container = stub_container(conversation_services=build_conversation_services(database))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/v1/conversations/missing/retry")

    assert response.status_code == 404
