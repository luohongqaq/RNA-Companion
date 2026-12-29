"""验证两个对话在同一个派发器里并行推进。"""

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
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.reply_inputs import build_input_processor
from tests.support.reply_service import build_executor
from tests.support.wait_until import wait_until


class GatedProducer(ReplyWriter):
    """一个对话卡在门上，另一个照常返回。

    Args:
        blocked: 需要等的那个对话标识。
    """

    def __init__(self, blocked: str) -> None:
        self._blocked = blocked
        self.gate = asyncio.Event()
        self.started: set[str] = set()
        self.first_started = asyncio.Event()
        self._running = 0
        self.max_running = 0

    async def write(self, request):
        """生成一条草稿；被卡住的那个对话会一直等门开。

        Args:
            request: 生成请求。

        Returns:
            固定正文的草稿。
        """
        self.started.add(request.conversation_id)
        self._running += 1
        self.max_running = max(self.max_running, self._running)
        try:
            if request.conversation_id != self._blocked:
                # 另一个对话等卡住的那个先开始，两条同时在飞才谈得上并行。
                await asyncio.wait_for(self.first_started.wait(), timeout=3)
            else:
                self.first_started.set()
                await self.gate.wait()
            return ReplyDraft.from_content("我在")
        finally:
            self._running -= 1


async def character_replies(service, conversation_id):
    """读出一个对话里角色已经发出的消息正文。"""
    page = await service.list_messages(conversation_id, None, None, 50)
    return [message.content for message in page.items if message.role == "character"]


async def test_two_conversations_run_at_the_same_time(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        store = SQLiteConversationStore(database)
        reply_store = SQLiteReplyJobStore(database)
        first = (await store.get_or_create_conversation("char-a")).conversation
        second = (await store.get_or_create_conversation("char-b")).conversation

        writer = GatedProducer(blocked=first.conversation_id)
        runner = JobRunner(
            ReplyJobSource(reply_store),
            build_executor(reply_store, writer, build_input_processor()),
            worker_slots=2,
            polling_interval=0.05,
        )
        service = build_conversation_services(database, notify=runner.notify).messages
        await runner.start()
        try:
            await service.accept_message(
                first.conversation_id, MessageCommand(request_id="r1", content="在吗"),
            )
            await service.accept_message(
                second.conversation_id, MessageCommand(request_id="r2", content="在吗"),
            )

            # A 卡在生成里，B 不应该跟着卡：B 的回复先落库。
            await wait_until(lambda: _has_reply(service, second))
            assert await character_replies(service, first.conversation_id) == []
            assert writer.max_running == 2

            writer.gate.set()
            await wait_until(lambda: _has_reply(service, first))
        finally:
            await runner.stop()

        assert await character_replies(service, first.conversation_id) == ["我在"]
        assert await character_replies(service, second.conversation_id) == ["我在"]


async def _has_reply(service, conversation):
    """判断这个对话是否已经有角色回复。"""
    return bool(await character_replies(service, conversation.conversation_id))
