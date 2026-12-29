"""回合上下文：历史只含已完成的回合，候选回复不进历史。"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest

from features.conversation import CONVERSATION_SCHEMA, SQLiteConversationStore, build_conversation_services, build_conversation_runtime
from contracts.conversation import MessageCommand
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.reply_service import adopt_draft
from shared.errors import NotFoundError


@asynccontextmanager
async def open_stores(tmp_path):
    """建库并交出对话仓储和回复任务仓储。"""

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        yield SQLiteConversationStore(database), SQLiteReplyJobStore(database)


async def accept(store, conversation_id, request_id, content):
    """收一条用户消息，返回回执。"""

    return await store.accept_message(
        conversation_id, MessageCommand(request_id=request_id, content=content),
        payload_hash=f"hash-{request_id}",
    )


async def complete_reply(store, job_id, content):
    """把一条任务领走并采用，模拟一次成功的生成。"""

    now = datetime.now(timezone.utc)
    claimed = await store.claim_reply_job(job_id, now, now + timedelta(seconds=30))
    await adopt_draft(store, claimed, ReplyDraft(content=content), now)


@pytest.mark.parametrize("with_runtime", [False, True])
async def test_context_reads_committed_input_from_both_builders(tmp_path, with_runtime):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_runtime(database)[0] if with_runtime else build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        cid = conversation.conversation_id
        accepted = await services.messages.accept_message(
            cid, MessageCommand(request_id="r1", content="第一句"),
        )

        assert await services.context.get_conversation(cid) == conversation
        context = await services.context.get_turn_context(cid, accepted.turn_id)
        assert context.history == ()
        assert context.predecessor_window_id is None
        assert [(m.role, m.content) for m in context.current_input] == [("user", "第一句")]


async def test_current_turn_is_not_history(tmp_path):
    async with open_stores(tmp_path) as (store, _):
        conversation = (await store.get_or_create_conversation("char_00000001")).conversation
        accepted = await accept(store, conversation.conversation_id, "r1", "第一句")

        context = await store.get_turn_context(conversation.conversation_id, accepted.turn_id)

    assert context.history == ()
    assert [message.content for message in context.current_input] == ["第一句"]


async def test_adopted_reply_becomes_history_for_the_next_turn(tmp_path):
    async with open_stores(tmp_path) as (store, reply_job_store):
        conversation = (await store.get_or_create_conversation("char_00000001")).conversation
        first = await accept(store, conversation.conversation_id, "r1", "第一句")
        await complete_reply(reply_job_store, first.job_id, "第一句的回复")

        second = await accept(store, conversation.conversation_id, "r2", "第二句")
        context = await store.get_turn_context(conversation.conversation_id, second.turn_id)

    # 上一轮的用户消息和角色回复都在历史里；本轮只有用户刚说的这句。
    assert [message.content for message in context.history] == ["第一句", "第一句的回复"]
    assert [message.content for message in context.current_input] == ["第二句"]


async def test_unknown_conversation_is_not_found(tmp_path):
    async with open_stores(tmp_path) as (store, _):
        with pytest.raises(NotFoundError):
            await store.get_turn_context("missing", "t1")
