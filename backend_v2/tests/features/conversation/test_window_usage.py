"""窗口用量：只算完整轮，按回合行累加。"""

import pytest
from sqlalchemy import text

from features.conversation import CONVERSATION_SCHEMA, ReplyJobSource, build_conversation_services
from contracts.conversation import MessageCommand
from contracts.conversation import WindowUsage
from features.conversation.conversation_store_sqlite import SQLiteConversationStore
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.time import BackendTime
from tests.support.reply_service import adopt_draft


async def current_window_id(database) -> str:
    """取当前窗口的标识。

    Args:
        database: 已打开的业务库。

    Returns:
        当前窗口标识。
    """

    async with database.db_session() as session:
        return (
            await session.execute(text("SELECT window_id FROM windows WHERE status = 'current'"))
        ).scalar_one()


async def adopt_one(database, conversation_id: str, request_id: str, tokens: int) -> None:
    """收一条消息并采用一条回复，把这一轮的 token 数写进去。

    Args:
        database: 已打开的业务库。
        conversation_id: 对话标识。
        request_id: 这条消息的请求标识。
        tokens: 这一轮的 token 数。
    """

    service = build_conversation_services(database).messages
    await service.accept_message(conversation_id, MessageCommand(request_id=request_id, content="在吗"))
    store = SQLiteReplyJobStore(database)
    source = ReplyJobSource(store)
    claimed = await source.claim((await source.scan(10))[0])
    await adopt_draft(store, claimed, ReplyDraft(content="我在。"), BackendTime.now(), tokens)


async def test_usage_ignores_the_turn_in_progress(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        store = SQLiteConversationStore(database)

        await services.messages.accept_message(
            conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
        )
        window_id = await current_window_id(database)

        assert await store.read_window_usage(window_id) == WindowUsage(0, 0)


async def test_usage_sums_complete_turns(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        conversation = (await service.open_conversation("c1")).conversation
        store = SQLiteConversationStore(database)

        await adopt_one(database, conversation.conversation_id, "r1", 42)
        window_id = await current_window_id(database)
        assert await store.read_window_usage(window_id) == WindowUsage(42, 1)

        await adopt_one(database, conversation.conversation_id, "r2", 58)
        assert await store.read_window_usage(window_id) == WindowUsage(100, 2)


def test_usage_only_counts_this_window():
    # 继承的摘要与尾部不进窗口额度，用量对象里也就没有这两个字段。
    assert tuple(WindowUsage.__dataclass_fields__) == ("dialogue_tokens", "dialogue_turns")


def test_negative_usage_is_rejected():
    with pytest.raises(ValueError):
        WindowUsage(dialogue_tokens=-1, dialogue_turns=0)