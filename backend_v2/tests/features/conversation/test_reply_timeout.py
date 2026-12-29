"""验证执行预算：超时按失败收尾并重试，槽被占时收消息不受影响。"""

import asyncio

import pytest
from sqlalchemy import text

import features.conversation.reply_processing as reply_processing
from features.conversation import (
    CONVERSATION_SCHEMA,
    ReplyJobSource,
    SQLiteConversationStore,
    build_conversation_services,
)
from contracts.conversation import MessageCommand
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from features.reply import ReplyWriter
from infrastructure.jobs import JobRunner
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.jobs import Lease
from tests.support.reply_inputs import build_input_processor
from tests.support.reply_service import build_executor
from tests.support.wait_until import wait_until


class HangingProducer(ReplyWriter):
    """永远不返回，模拟模型服务卡死。"""

    async def write(self, request):
        """一直等下去。

        Args:
            request: 生成请求。

        Returns:
            不会返回。
        """
        await asyncio.sleep(30)


class SlowProducer(ReplyWriter):
    """慢慢返回，但还在预算内。"""

    async def write(self, request):
        """睡一小会儿再返回。

        Args:
            request: 生成请求。

        Returns:
            固定正文。
        """
        await asyncio.sleep(0.1)
        return ReplyDraft.from_content("慢但会回")


class SelectiveProducer(ReplyWriter):
    """只卡住指定对话，其他对话正常回复。

    Args:
        hang_for: 要卡住的对话标识。
    """

    def __init__(self, hang_for: str) -> None:
        self._hang_for = hang_for

    async def write(self, request):
        """卡住指定的那个对话，其余立刻返回。

        Args:
            request: 生成请求。

        Returns:
            固定正文；被卡住的对话不会返回。
        """
        if request.conversation_id == self._hang_for:
            await asyncio.sleep(30)
        return ReplyDraft.from_content("我在")


async def claim_one(database):
    """建对话、发消息、领一条任务。"""
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation("c1")).conversation
    await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
    )
    store = SQLiteReplyJobStore(database)
    source = ReplyJobSource(store)
    claimed = await source.claim((await source.scan(10))[0])
    return store, claimed


async def job_state(database, job_id):
    """读出任务状态与失败信息。"""
    async with database.db_session() as session:
        return (
            await session.execute(
                text("SELECT state, failure_json FROM reply_jobs WHERE job_id = :j"),
                {"j": job_id},
            )
        ).one()


async def roles_of(store, conversation_id):
    """读出这个对话里消息的角色顺序。"""
    page = await store.list_messages(conversation_id, None, None, 50)
    return [message.role for message in page.items]


async def test_timeout_marks_failure_and_schedules_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_processing, "REPLY_LEASE", Lease(15.0, heartbeat=0.02))
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        store, claimed = await claim_one(database)
        executor = build_executor(store, HangingProducer(), build_input_processor(), timeout_seconds=0.1)

        with pytest.raises(TimeoutError):
            await executor.execute(claimed)

        state, failure = await job_state(database, claimed.job_id)

    # 超时不是"卡死"，它走失败收尾：还有次数就排进下一次重试。
    assert state == "ready"
    assert "TimeoutError" in failure


async def test_generation_within_budget_is_not_killed(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_processing, "REPLY_LEASE", Lease(15.0, heartbeat=0.02))
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        store, claimed = await claim_one(database)
        executor = build_executor(store, SlowProducer(), build_input_processor(), timeout_seconds=5)

        await executor.execute(claimed)
        roles = await roles_of(SQLiteConversationStore(database), claimed.conversation_id)

    assert roles == ["user", "character"]


async def test_slot_full_still_accepts_and_recovers_after_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_processing, "REPLY_LEASE", Lease(15.0, heartbeat=0.02))
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        store = SQLiteConversationStore(database)
        reply_store = SQLiteReplyJobStore(database)
        first = (await store.get_or_create_conversation("char-a")).conversation
        second = (await store.get_or_create_conversation("char-b")).conversation
        writer = SelectiveProducer(hang_for=first.conversation_id)
        runner = JobRunner(
            ReplyJobSource(reply_store),
            build_executor(reply_store, writer, build_input_processor(), timeout_seconds=0.2),
            worker_slots=1,
            polling_interval=0.05,
        )
        service = build_conversation_services(database, notify=runner.notify).messages

        await runner.start()
        try:
            # 唯一的槽被 A 卡住（它会在 0.2 秒后超时）。
            await service.accept_message(
                first.conversation_id, MessageCommand(request_id="r1", content="在吗"),
            )
            # 槽满的时候收消息照样成功：落库即返回，不等槽。
            accepted = await service.accept_message(
                second.conversation_id, MessageCommand(request_id="r2", content="在吗"),
            )

            # A 超时把槽还回来，B 被扫到并正常回复。
            await wait_until(lambda: _answered(store, second.conversation_id))
        finally:
            await runner.stop()

        roles = await roles_of(store, second.conversation_id)

    assert accepted.job_id
    assert roles == ["user", "character"]


async def _answered(store, conversation_id):
    """这个对话是否已经有角色回复。"""
    return await roles_of(store, conversation_id) == ["user", "character"]
