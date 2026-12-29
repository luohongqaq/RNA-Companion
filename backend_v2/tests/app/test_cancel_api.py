"""验证取消的 HTTP 接口与"停下正在跑的生成"。"""

import asyncio

from httpx import ASGITransport, AsyncClient

from app.main import create_app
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
from tests.support.app_container import stub_container
from tests.support.wait_until import wait_until


class BlockingProducer(ReplyWriter):
    """第一次生成一直卡着，直到被取消。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = 0

    async def write(self, request):
        """记下开始，然后一直等。

        Args:
            request: 生成请求。

        Returns:
            永远不会返回。
        """
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return ReplyDraft.from_content("不该出现")


async def test_cancel_endpoint_is_idempotent(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        app = create_app()
        app.state.container = stub_container(conversation_services=build_conversation_services(database))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            conversation_id = conversation.json()["conversation_id"]
            await client.post(
                f"/api/v1/conversations/{conversation_id}/messages",
                json={"request_id": "r1", "content": "在吗"},
            )

            first = await client.post(f"/api/v1/conversations/{conversation_id}/cancel")
            second = await client.post(f"/api/v1/conversations/{conversation_id}/cancel")
            events = await client.get(f"/api/v1/conversations/{conversation_id}/events")

    assert first.status_code == 200
    assert first.json()["cancelled"] is True
    assert isinstance(first.json()["event_id"], int)
    # 再取消一次不是错误：回复可能刚好完成，重复点击也很常见。
    assert second.status_code == 200
    assert second.json() == {"cancelled": False, "event_id": None}
    assert [item["kind"] for item in events.json()["items"]] == ["reply_cancelled"]


async def test_cancel_unknown_conversation_returns_404(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        app = create_app()
        app.state.container = stub_container(conversation_services=build_conversation_services(database))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/v1/conversations/missing/cancel")

    assert response.status_code == 404


async def test_cancel_stops_a_running_generation(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        store = SQLiteConversationStore(database)
        reply_store = SQLiteReplyJobStore(database)
        writer = BlockingProducer()
        invalidation = AsyncioKeyedNotifier()
        runner = JobRunner(
            ReplyJobSource(reply_store),
            build_executor(reply_store, writer, build_input_processor(), invalidation=invalidation),
            polling_interval=0.05,
        )
        service = build_conversation_services(
            database, notify=runner.notify, invalidate=invalidation.publish,
        ).messages
        conversation = (await store.get_or_create_conversation("c1")).conversation
        conversation_id = conversation.conversation_id

        await runner.start()
        try:
            await service.accept_message(
                conversation_id, MessageCommand(request_id="r1", content="在吗"),
            )
            await wait_until(lambda: writer.started.is_set())

            await service.cancel_reply(conversation_id)

            # 取消之后，生成被掐掉，槽回到池子里。
            await wait_until(lambda: writer.cancelled == 1)
        finally:
            await runner.stop()

        page = await store.list_messages(conversation_id, None, None, 10)
        assert [message.role for message in page.items] == ["user"]
