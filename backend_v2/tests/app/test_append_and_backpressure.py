"""验证追加输入作废在途回复，以及队列满时的背压。"""

import asyncio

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
from infrastructure.signals import AsyncioKeyedNotifier
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.reply_inputs import build_input_processor
from tests.support.reply_service import build_executor
from tests.support.wait_until import wait_until


class RecordingProducer(ReplyWriter):
    """按输入代次返回不同正文；第一次生成可以卡住。"""

    def __init__(self, gate_first=False):
        self.gate = asyncio.Event() if gate_first else None
        self.calls = []
        self.cancelled = 0

    async def write(self, request):
        """记下这次生成，按输入版本给出正文。

        Args:
            request: 生成请求。

        Returns:
            带输入版本的草稿。
        """
        self.calls.append(request.input_version)
        if self.gate is not None and len(self.calls) == 1:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        return ReplyDraft.from_content(f"回复{request.input_version}")


async def replies(service, conversation_id):
    """读出一个对话里角色已经发出的消息正文。"""
    page = await service.list_messages(conversation_id, None, None, 50)
    return [message.content for message in page.items if message.role == "character"]


def build_runner(store, writer, **kwargs):
    """按默认槽位和扫描间隔装配一个派发器。"""
    return JobRunner(
        ReplyJobSource(store),
        build_executor(store, writer, build_input_processor()),
        polling_interval=kwargs.pop("polling_interval", 0.05),
        **kwargs,
    )


async def test_append_discards_the_in_flight_reply(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        store = SQLiteConversationStore(database)
        reply_store = SQLiteReplyJobStore(database)
        writer = RecordingProducer(gate_first=True)
        runner = build_runner(reply_store, writer)
        service = build_conversation_services(database, notify=runner.notify).messages
        conversation = (await store.get_or_create_conversation("char-a")).conversation
        cid = conversation.conversation_id

        await runner.start()
        try:
            await service.accept_message(cid, MessageCommand(request_id="r1", content="在吗"))
            await wait_until(lambda: writer.calls == [1])

            # 第一条还在生成，用户又发了一条：旧任务被置 obsolete，新任务 ready。
            await service.accept_message(cid, MessageCommand(request_id="r2", content="在吗？"))
            writer.gate.set()

            await wait_until(lambda: _has_reply(service, cid))
        finally:
            await runner.stop()

        # 只留下第二条输入对应的那条回复：迟到的第一份草稿没有提交。
        assert writer.calls == [1, 2]
        assert await replies(service, cid) == ["回复2"]


async def _has_reply(service, conversation_id):
    """判断这个对话是否已经有角色回复。"""
    return bool(await replies(service, conversation_id))


async def test_append_runs_while_the_first_generation_is_still_blocked(tmp_path):
    # 第一条卡在门上不放，第二条必须已经开始并完成——这正是"每键允许一条重叠"。
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        store = SQLiteConversationStore(database)
        reply_store = SQLiteReplyJobStore(database)
        writer = RecordingProducer(gate_first=True)
        runner = build_runner(reply_store, writer)
        service = build_conversation_services(database, notify=runner.notify).messages
        conversation = (await store.get_or_create_conversation("char-a")).conversation
        cid = conversation.conversation_id

        await runner.start()
        try:
            await service.accept_message(cid, MessageCommand(request_id="r1", content="在吗"))
            await wait_until(lambda: writer.calls == [1])

            await service.accept_message(cid, MessageCommand(request_id="r2", content="在吗？"))
            await wait_until(lambda: _has_reply(service, cid))

            # 第一条还卡着，第二条已经回复完：新输入没有等旧生成。
            assert not writer.gate.is_set()
            assert writer.calls == [1, 2]
        finally:
            writer.gate.set()
            await runner.stop()


async def test_append_cancels_the_old_generation_without_waiting_for_a_heartbeat(tmp_path):
    # 心跳是 5 秒；这里 3 秒内旧生成就得停下，说明是作废信号叫醒的，不是心跳。
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        store = SQLiteConversationStore(database)
        reply_store = SQLiteReplyJobStore(database)
        writer = RecordingProducer(gate_first=True)
        invalidation = AsyncioKeyedNotifier()
        runner = JobRunner(
            ReplyJobSource(reply_store),
            build_executor(reply_store, writer, build_input_processor(), invalidation=invalidation),
            polling_interval=0.05,
        )
        service = build_conversation_services(
            database, notify=runner.notify, invalidate=invalidation.publish,
        ).messages
        conversation = (await store.get_or_create_conversation("char-a")).conversation
        cid = conversation.conversation_id

        await runner.start()
        try:
            await service.accept_message(cid, MessageCommand(request_id="r1", content="在吗"))
            await wait_until(lambda: writer.calls == [1])

            await service.accept_message(cid, MessageCommand(request_id="r2", content="在吗？"))
            await wait_until(lambda: writer.cancelled == 1)

            # 旧生成被取消，新的照常完成。
            await wait_until(lambda: _has_reply(service, cid))
        finally:
            writer.gate.set()
            await runner.stop()

        assert writer.calls == [1, 2]
        assert await replies(service, cid) == ["回复2"]


async def test_full_queue_still_accepts_and_scan_recovers(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        store = SQLiteConversationStore(database)
        reply_store = SQLiteReplyJobStore(database)
        writer = RecordingProducer()
        # 一个槽、一个队列格：第二条消息的通知一定放不进去。
        runner = build_runner(reply_store, writer, queue_size=1)
        outcomes = []

        def notify(candidate):
            outcomes.append(runner.notify(candidate))
            return outcomes[-1]

        service = build_conversation_services(database, notify=notify).messages
        first = (await store.get_or_create_conversation("char-a")).conversation
        second = (await store.get_or_create_conversation("char-b")).conversation

        # 派发器还没启动，通知只能待在队列里。
        await service.accept_message(first.conversation_id, MessageCommand(request_id="r1", content="在吗"))
        await service.accept_message(
            second.conversation_id, MessageCommand(request_id="r2", content="在吗"),
        )

        # 收消息不受队列影响：两条回执都拿到了，只是第二条通知被丢。
        assert outcomes == [True, False]

        await runner.start()
        try:
            await wait_until(
                lambda: _both_answered(service, first.conversation_id, second.conversation_id)
            )
        finally:
            await runner.stop()

        assert sorted(writer.calls) == [1, 1]


async def _both_answered(service, first_id, second_id):
    """两个对话都拿到角色回复。"""
    return bool(await replies(service, first_id)) and bool(await replies(service, second_id))
