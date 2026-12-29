"""验证按角色取得对话的持久化行为。"""

import asyncio

from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from contracts.conversation import Conversation, ConversationSummary, OpenConversationResult
from infrastructure.sqlite import SchemaMigrator, open_sqlite


async def test_creates_only_once_per_character(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        first = await service.open_conversation("c1")
        second = await service.open_conversation("c1")

    assert isinstance(first, OpenConversationResult)
    assert isinstance(first.conversation, Conversation)
    assert first.created is True
    assert second.created is False
    assert first.conversation == second.conversation
    assert second.conversation.character_id == "c1"


async def test_list_and_detail_share_the_same_summary(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        assert await service.list_conversations("c1") == ()
        opened = await service.open_conversation("c1")
        summary = await service.read_conversation_summary(opened.conversation.conversation_id)
        assert isinstance(summary, ConversationSummary)
        assert await service.list_conversations("c1") == (summary,)
        assert summary.current_window_id is None
        assert summary.last_message_at is None


async def test_different_characters_get_different_conversations(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        first = (await service.open_conversation("c1")).conversation
        second = (await service.open_conversation("c2")).conversation

    assert first.conversation_id != second.conversation_id


async def test_concurrent_entries_share_one_conversation(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        results = await asyncio.gather(*(service.open_conversation("c1") for _ in range(4)))

    assert sum(result.created for result in results) == 1
    assert len({result.conversation.conversation_id for result in results}) == 1
