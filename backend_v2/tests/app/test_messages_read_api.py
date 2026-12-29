"""通过 HTTP 验证消息读取：连续线与按窗口翻页。"""

from features.conversation import CONVERSATION_SCHEMA
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.app_container import open_client


async def test_reads_the_whole_conversation_oldest_first(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            conversation_id = conversation.json()["conversation_id"]
            await client.post(
                f"/api/v1/conversations/{conversation_id}/messages",
                json={"request_id": "r1", "content": "第一句"},
            )
            await client.post(
                f"/api/v1/conversations/{conversation_id}/messages",
                json={"request_id": "r2", "content": "第二句"},
            )
            response = await client.get(f"/api/v1/conversations/{conversation_id}/messages")

    body = response.json()
    assert response.status_code == 200
    assert [item["content"] for item in body["items"]] == ["第一句", "第二句"]
    assert set(body["items"][0]) == {
        "message_id", "turn_id", "role", "content", "created_at", "client_created_at",
        "pose_name", "expression_name",
    }
    assert body["window_id"] is None
    assert body["older_window_id"] is None
    assert body["newer_window_id"] is None
    assert body["next_cursor"] is None


async def test_pages_backwards_with_the_returned_cursor(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            conversation_id = conversation.json()["conversation_id"]
            for index in (1, 2, 3):
                await client.post(
                    f"/api/v1/conversations/{conversation_id}/messages",
                    json={"request_id": f"r{index}", "content": f"第{index}句"},
                )
            url = f"/api/v1/conversations/{conversation_id}/messages"
            latest = await client.get(url, params={"limit": 2})
            older = await client.get(url, params={"limit": 2, "cursor": latest.json()["next_cursor"]})

    assert [item["content"] for item in latest.json()["items"]] == ["第2句", "第3句"]
    assert older.status_code == 200
    assert [item["content"] for item in older.json()["items"]] == ["第1句"]
    assert older.json()["next_cursor"] is None


async def test_window_read_reports_the_window_and_both_neighbours(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            conversation_id = conversation.json()["conversation_id"]
            await client.post(
                f"/api/v1/conversations/{conversation_id}/messages",
                json={"request_id": "r1", "content": "你好"},
            )
            window = (await client.get(f"/api/v1/conversations/{conversation_id}/windows")).json()
            window_id = window["items"][0]["window_id"]
            response = await client.get(
                f"/api/v1/conversations/{conversation_id}/messages", params={"window_id": window_id},
            )

    body = response.json()
    assert response.status_code == 200
    assert body["window_id"] == window_id
    assert [item["content"] for item in body["items"]] == ["你好"]
    # 只有一个窗口：两边都没有相邻的一段。
    assert body["older_window_id"] is None
    assert body["newer_window_id"] is None


async def test_bad_cursor_is_rejected(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            url = f"/api/v1/conversations/{conversation.json()['conversation_id']}/messages"
            response = await client.get(url, params={"cursor": "3:7"})

    assert response.status_code == 422
    assert response.json()["code"] == "invalid_input"


async def test_unknown_conversation_and_window_return_404(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            missing_conversation = await client.get("/api/v1/conversations/missing/messages")
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            missing_window = await client.get(
                f"/api/v1/conversations/{conversation.json()['conversation_id']}/messages",
                params={"window_id": "missing"},
            )

    assert missing_conversation.status_code == 404
    assert missing_window.status_code == 404
    assert missing_window.json()["code"] == "not_found"