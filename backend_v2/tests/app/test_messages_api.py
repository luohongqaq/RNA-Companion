"""通过 HTTP 验证收消息的 202 回执与幂等语义。"""

from httpx import ASGITransport, AsyncClient

from app.main import create_app
from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.app_container import stub_container


FIELDS = {
    "request_id", "message_id", "turn_id", "input_version",
    "job_id", "save_state", "generation_state",
}


async def test_message_routes_only_need_message_service(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        base = f"/api/v1/conversations/{conversation.conversation_id}"
        app = create_app()
        app.state.container = stub_container(message_service=services.messages)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(f"{base}/reply")).json()["state"] == "idle"
            assert (await client.get("/api/v1/conversations/missing/reply")).status_code == 404
            accepted = await client.post(
                f"{base}/messages", json={"request_id": "r1", "content": "你好"},
            )
            assert accepted.status_code == 202
            page = await client.get(f"{base}/messages")
            assert page.json()["items"][0]["message_id"] == accepted.json()["message_id"]
            retry = await client.post(f"{base}/retry")
            assert retry.json() == {"retried": False, "job_id": None}
            job_id = accepted.json()["job_id"]
            status = (await client.get(f"{base}/reply")).json()
            assert status["job_id"] == job_id and status["state"] == "ready"
            assert status["can_cancel"] and not status["dispatcher_enabled"]
            assert not (await client.post(f"{base}/cancel?job_id=old")).json()["cancelled"]
            cancelled = await client.post(f"{base}/cancel")
            assert cancelled.json()["cancelled"] is True
            status = (await client.get(f"{base}/reply")).json()
            assert status["state"] == "cancelled" and status["can_retry"]
            assert not (await client.post(f"{base}/retry?job_id=old")).json()["retried"]
            retry_url = f"{base}/retry?job_id={job_id}"
            assert (await client.post(retry_url)).json() == {"retried": True, "job_id": job_id}
            assert not (await client.post(retry_url)).json()["retried"]
            second = await client.post(f"{base}/messages", json={"request_id": "r2", "content": "追加"})
            assert not (await client.post(f"{base}/cancel?job_id={job_id}")).json()["cancelled"]
            assert (await client.get(f"{base}/reply")).json()["job_id"] == second.json()["job_id"]


async def test_accept_returns_202_and_replays_the_same_body(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        app = create_app()
        app.state.container = stub_container(conversation_services=build_conversation_services(database))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            url = f"/api/v1/conversations/{conversation.json()['conversation_id']}/messages"
            payload = {
                "request_id": "r1", "content": "你好", "character_id": "c1",
                "client_created_at": "2026-12-09T08:00:00+08:00",
            }
            first = await client.post(url, json=payload)
            again = await client.post(url, json={**payload, "client_created_at": "2026-12-09T00:00:00Z"})

    assert first.status_code == 202
    assert set(first.json()) == FIELDS
    assert again.status_code == 202
    assert again.json() == first.json()


async def test_unknown_conversation_returns_404(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        app = create_app()
        app.state.container = stub_container(conversation_services=build_conversation_services(database))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/v1/conversations/missing/messages",
                json={"request_id": "r1", "content": "你好"},
            )

    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


async def test_same_request_with_different_content_returns_409(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        app = create_app()
        app.state.container = stub_container(conversation_services=build_conversation_services(database))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            url = f"/api/v1/conversations/{conversation.json()['conversation_id']}/messages"
            await client.post(url, json={"request_id": "r1", "content": "一"})
            response = await client.post(url, json={"request_id": "r1", "content": "二"})

    assert response.status_code == 409
    assert response.json()["code"] == "idempotency_conflict"


async def test_client_time_without_timezone_is_rejected(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        app = create_app()
        app.state.container = stub_container(conversation_services=build_conversation_services(database))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            url = f"/api/v1/conversations/{conversation.json()['conversation_id']}/messages"
            response = await client.post(
                url,
                json={
                    "request_id": "r1",
                    "content": "你好",
                    "client_created_at": "2026-12-09T00:00:00",
                },
            )

    assert response.status_code == 422
    assert response.json()["errors"] == [
        {"loc": ["body", "client_created_at"], "type": "value_error"}
    ]


async def test_empty_content_is_rejected(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        app = create_app()
        app.state.container = stub_container(conversation_services=build_conversation_services(database))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            url = f"/api/v1/conversations/{conversation.json()['conversation_id']}/messages"
            response = await client.post(url, json={"request_id": "r1", "content": ""})

    assert response.status_code == 422
    assert response.json()["code"] == "request_validation_error"
