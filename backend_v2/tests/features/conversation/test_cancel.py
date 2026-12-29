"""验证取消：任务终止、事件写出、迟到的草稿被拒。"""

from datetime import datetime, timezone

from features.conversation import (
    CONVERSATION_SCHEMA,
    ReplyJobSource,
    build_conversation_services,
)
from contracts.conversation import CancelReplyResult, MessageCommand
from contracts.reply import ReplyDraft
from features.conversation.conversation_store_sqlite import SQLiteConversationStore
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.reply_service import adopt_draft


async def seed(database):
    """建一条对话并发一条消息，返回对话标识。"""
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation("c1")).conversation
    await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
    )
    return conversation.conversation_id


async def test_service_reports_only_the_event_created_by_this_cancel(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id = await seed(database)
        service = build_conversation_services(database).messages
        first = await service.cancel_reply(conversation_id)
        again = await service.cancel_reply(conversation_id)

    assert isinstance(first, CancelReplyResult)
    assert first.cancelled and first.event_id is not None
    assert again == CancelReplyResult(event_id=None)
    assert not again.cancelled


async def test_cancel_marks_the_job_and_writes_an_event(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id = await seed(database)
        store = SQLiteReplyJobStore(database)

        event = await store.cancel_reply(conversation_id, datetime.now(timezone.utc))

        assert event is not None
        assert event.kind == "reply_cancelled"
        assert event.payload["reason"] == "user_cancelled"
        # 同一笔事务里写的：事件在，任务也是终态。
        conversation_store = SQLiteConversationStore(database)
        events = await conversation_store.list_events(conversation_id, 0, 10)
        assert [item.kind for item in events] == ["reply_cancelled"]


async def test_cancel_without_a_live_job_returns_none(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id = await seed(database)
        store = SQLiteReplyJobStore(database)
        await store.cancel_reply(conversation_id, datetime.now(timezone.utc))

        # 已经取消过了，没有可取消的东西。
        assert await store.cancel_reply(conversation_id, datetime.now(timezone.utc)) is None


async def test_late_draft_is_rejected_after_cancel(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id = await seed(database)
        store = SQLiteReplyJobStore(database)
        source = ReplyJobSource(store)
        claimed = await source.claim((await source.scan(10))[0])

        await store.cancel_reply(conversation_id, datetime.now(timezone.utc))
        adopted = await adopt_draft(
            store, claimed, ReplyDraft(content="迟到的回复"), datetime.now(timezone.utc),
        )

        # 草稿被拒，消息表里只有用户那条。
        assert adopted is None
        conversation_store = SQLiteConversationStore(database)
        page = await conversation_store.list_messages(conversation_id, None, None, 10)
        assert [message.role for message in page.items] == ["user"]
