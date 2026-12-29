"""通过 HTTP 验证窗口列表与命名。"""

from features.conversation import CONVERSATION_SCHEMA
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.app_container import open_client


async def test_list_shows_the_current_window_first(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            conversation_id = conversation.json()["conversation_id"]
            await client.post(
                f"/api/v1/conversations/{conversation_id}/messages",
                json={"request_id": "r1", "content": "你好"},
            )
            response = await client.get(f"/api/v1/conversations/{conversation_id}/windows")

    body = response.json()
    assert response.status_code == 200
    assert len(body["items"]) == 1
    assert "conversation_id" not in body["items"][0]
    assert body["items"][0]["status"] == "current"
    assert body["items"][0]["title"] is None
    assert body["items"][0]["sealed_at"] is None
    assert body["next_cursor"] is None


async def test_unknown_conversation_returns_404(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            response = await client.get("/api/v1/conversations/missing/windows")

    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


async def test_out_of_range_paging_is_rejected(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            url = f"/api/v1/conversations/{conversation.json()['conversation_id']}/windows"
            too_small = await client.get(url, params={"limit": 0})
            too_large = await client.get(url, params={"limit": 101})
            bad_cursor = await client.get(url, params={"cursor": 0})

    assert [too_small.status_code, too_large.status_code, bad_cursor.status_code] == [422, 422, 422]


async def test_rename_sets_and_clears_the_name(tmp_path):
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
            url = f"/api/v1/conversations/{conversation_id}/windows/{window['items'][0]['window_id']}"

            named = await client.patch(url, json={"title": "第一次见面"})
            cleared = await client.patch(url, json={"title": None})

    assert named.status_code == 200
    assert "conversation_id" not in named.json()
    assert named.json()["title"] == "第一次见面"
    assert cleared.status_code == 200
    assert cleared.json()["title"] is None


async def test_rename_missing_window_returns_404(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            url = f"/api/v1/conversations/{conversation.json()['conversation_id']}/windows/missing"
            response = await client.patch(url, json={"title": "名字"})

    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


async def test_rename_without_title_field_is_rejected(tmp_path):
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
            url = f"/api/v1/conversations/{conversation_id}/windows/{window['items'][0]['window_id']}"

            missing = await client.patch(url, json={})
            too_long = await client.patch(url, json={"title": "x" * 65})

    assert missing.status_code == 422
    assert too_long.status_code == 422