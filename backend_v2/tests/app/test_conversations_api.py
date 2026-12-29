"""通过 HTTP 验证进入对话的契约。"""

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.main import create_app
from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from contracts.conversation import MessageCommand
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.app_container import stub_container


URL = "/api/v1/conversations"


async def client_for(database):
    """构造一个不跑 lifespan 的客户端，并注入对话服务。

    Args:
        database: 已迁移的业务库。

    Returns:
        指向该应用的异步客户端。
    """
    app = create_app()
    # ASGITransport 不执行 lifespan，这里直接补齐路由需要的状态。
    app.state.container = stub_container(conversation_services=build_conversation_services(database))
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_creates_then_reuses_the_same_conversation(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with await client_for(database) as client:
            created = await client.post(URL, json={"character_id": "c1"})
            reused = await client.post(URL, json={"character_id": "c1"})

    assert created.status_code == 201
    assert set(created.json()) == {"conversation_id", "character_id", "created_at"}
    assert reused.status_code == 200
    assert created.json()["conversation_id"] == reused.json()["conversation_id"]
    assert created.json()["character_id"] == "c1"


async def test_empty_character_id_is_rejected(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with await client_for(database) as client:
            response = await client.post(URL, json={"character_id": ""})

    assert response.status_code == 422
    assert response.json()["code"] == "request_validation_error"


async def test_unknown_field_is_rejected(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with await client_for(database) as client:
            response = await client.post(URL, json={"character_id": "c1", "extra": 1})

    assert response.status_code == 422


async def test_lists_the_character_conversations_newest_first(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        first = (await services.conversations.open_conversation("c1")).conversation
        # 把第一条挪到更早并归档，模拟"开新对话"之后的样子。
        async with database.transaction() as session:
            await session.execute(
                text(
                    "UPDATE conversations SET created_at = '2026-01-01T00:00:00+00:00',"
                    " sealed_at = '2026-01-02T00:00:00+00:00' WHERE conversation_id = :id"
                ),
                {"id": first.conversation_id},
            )
        second = (await services.conversations.open_conversation("c1")).conversation
        await services.messages.accept_message(
            second.conversation_id, MessageCommand(request_id="r1", content="hi"),
        )

        async with await client_for(database) as client:
            response = await client.get(URL, params={"character_id": "c1"})
            empty = await client.get(URL, params={"character_id": "c2"})

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["conversation_id"] for item in items] == [
        second.conversation_id, first.conversation_id,
    ]
    assert items[0]["sealed_at"] is None
    assert items[0]["current_window_id"] is not None
    assert items[0]["last_message_at"] is not None
    assert items[1]["sealed_at"] == "2026-01-02T00:00:00Z"
    assert items[1]["current_window_id"] is None
    assert items[1]["last_message_at"] is None
    assert empty.json() == {"items": []}


async def test_reads_one_conversation_overview_and_rejects_unknown(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation = (await build_conversation_services(database).conversations.open_conversation("c1")).conversation

        async with await client_for(database) as client:
            found = await client.get(f"{URL}/{conversation.conversation_id}")
            missing = await client.get(f"{URL}/missing")
            invalid = await client.get(URL, params={"character_id": ""})

    assert found.status_code == 200
    assert found.json()["conversation_id"] == conversation.conversation_id
    assert found.json()["sealed_at"] is None
    assert missing.status_code == 404
    assert invalid.status_code == 422