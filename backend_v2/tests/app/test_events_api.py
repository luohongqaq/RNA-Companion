"""验证事件读取与 SSE 帧。"""

import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from anyio import CancelScope
from fastapi import Request
from httpx import ASGITransport, AsyncClient

from app.dependencies import get_event_service
from app.main import create_app
from app.routes.events import EventStream, stream_events, to_server_event
from app.schemas.event import ConversationEventResponse
from features.conversation import (
    CONVERSATION_SCHEMA,
    EventService,
    ReplyJobSource,
    build_conversation_services,
    build_conversation_runtime,
)
from contracts.conversation import ConversationEvent, ConversationEventKind, MessageCommand
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from features.reply import ReplyService
from features.reply.stub_writer import StubReplyWriter
from infrastructure.signals import AsyncioKeyedNotifier
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.reply_inputs import build_input_processor
from tests.support.reply_service import adopt_draft, build_executor
from tests.support.app_container import open_client, stub_container


async def first_frames(stream, count):
    """从无穷的事件流里取前几帧。

    Args:
        stream: 事件流。
        count: 取几帧。

    Returns:
        取到的帧。
    """

    frames = []
    async for frame in stream.frames():
        frames.append(frame)
        if len(frames) >= count:
            break
    return frames


async def seed_event(database):
    """建对话、发消息、领取并采用一条回复，产生一条事件。

    Args:
        database: 已打开的业务库。

    Returns:
        (对话标识, 事件)。
    """
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation("c1")).conversation
    await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
    )
    store = SQLiteReplyJobStore(database)
    source = ReplyJobSource(store)
    claimed = await source.claim((await source.scan(10))[0])
    await adopt_draft(store, claimed, ReplyDraft(content="我在"), datetime.now(timezone.utc))
    events = await services.events.list_events(conversation.conversation_id, 0, 10)
    assert isinstance(events[0], ConversationEvent)
    assert events[0].conversation_id == conversation.conversation_id
    assert events[0].kind is ConversationEventKind.REPLY_COMPLETED
    return conversation.conversation_id, events[0]


async def test_event_service_clamps_limits_for_direct_calls():
    store = AsyncMock()
    store.list_events.return_value = []
    service = EventService(store, None)
    for limit, expected in ((0, 1), (101, 100)):
        await service.list_events("c1", 7, limit)
        store.list_events.assert_awaited_with("c1", 7, expected)


async def test_event_route_uses_only_event_service():
    app = create_app()
    events = AsyncMock(spec=EventService)
    events.list_events.return_value = []
    app.state.container = stub_container(event_service=events)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/v1/conversations/c1/events"
        assert (await client.get(url)).status_code == 200
        assert (await client.get(url, params={"limit": 101})).status_code == 422
    events.list_events.assert_awaited_once_with("c1", 0, 50)


async def test_events_are_empty_before_any_reply(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
            response = await client.get(
                f"/api/v1/conversations/{conversation.json()['conversation_id']}/events"
            )

    assert response.status_code == 200
    assert response.json() == {"items": [], "next_cursor": None}


async def test_events_are_read_after_the_cursor(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, event = await seed_event(database)
        async with open_client(database) as client:
            url = f"/api/v1/conversations/{conversation_id}/events"
            first = await client.get(url)
            after = await client.get(url, params={"after": event.event_id})

    body = first.json()
    assert body["items"][0]["event_id"] == event.event_id
    assert body["items"][0]["kind"] == "reply_completed"
    assert body["items"][0]["payload"]["content"] == "我在"
    assert after.json() == {"items": [], "next_cursor": None}


async def test_unknown_conversation_returns_404(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with open_client(database) as client:
            response = await client.get("/api/v1/conversations/missing/events")

    assert response.status_code == 404


async def test_event_pages_resume_after_the_last_returned_id(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        cid, first = await seed_event(database)
        services = build_conversation_services(database)
        await services.messages.accept_message(cid, MessageCommand(request_id="r2", content="下一句"))
        second = await services.messages.cancel_reply(cid)
        async with open_client(database) as client:
            url = f"/api/v1/conversations/{cid}/events"
            page = (await client.get(url, params={"limit": 1})).json()
            assert page["next_cursor"] == first.event_id
            rest = (await client.get(url, params={"after": page["next_cursor"]})).json()

    assert [item["event_id"] for item in page["items"]] == [first.event_id]
    assert [item["event_id"] for item in rest["items"]] == [second.event_id]
    assert rest["items"][0]["kind"] == "reply_cancelled"
    assert rest["next_cursor"] is None


async def test_event_frame_carries_id_event_and_data(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, event = await seed_event(database)
        frame = to_server_event(ConversationEventResponse.model_validate(event))

    assert frame.id == str(event.event_id)
    assert frame.event == "reply_completed"
    payload = json.loads(frame.data)
    assert payload["payload"]["content"] == "我在"


async def test_stream_replays_existing_events(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, event = await seed_event(database)
        stream = EventStream(build_conversation_services(database).events, conversation_id, 0)

        frames = await first_frames(stream, 2)

    # 首帧只带 retry，第二帧才是补发的事件。
    assert frames[0].retry == 3000
    assert frames[1].id == str(event.event_id)


async def test_reconnect_skips_the_last_delivered_event(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        cid, first = await seed_event(database)
        services = build_conversation_services(database)
        await services.messages.accept_message(cid, MessageCommand(request_id="r2", content="再问一句"))
        second = await services.messages.cancel_reply(cid)
        headers = [(b"last-event-id", str(first.event_id).encode())]
        request = Request({"type": "http", "headers": headers})
        response = await stream_events(cid, services.events, request)
        frames = response.body_iterator
        async with asyncio.timeout(2):
            await anext(frames)
            frame = await anext(frames)
            await frames.aclose()

    assert frame.id == str(second.event_id)
    assert frame.event == "reply_cancelled"


async def test_stream_disconnect_lets_in_progress_read_finish():
    read_started = asyncio.Event()
    release_read = asyncio.Event()
    read_finished = asyncio.Event()

    class Service:
        async def list_events(self, conversation_id, after, limit):
            read_started.set()
            await release_read.wait()
            read_finished.set()
            return []

        async def wait_for_events(self, conversation_id, seconds):
            await asyncio.sleep(seconds)

    scope = CancelScope()

    async def consume():
        with scope:
            async for _ in EventStream(Service(), "c1", 0).frames():
                pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(read_started.wait(), timeout=1.0)
    scope.cancel()
    release_read.set()
    await asyncio.wait_for(task, timeout=1.0)
    assert read_finished.is_set()


async def test_notifier_wakes_a_waiter():
    notifier = AsyncioKeyedNotifier()

    async def wait_once() -> None:
        await notifier.wait("c1", 5.0)

    async with asyncio.TaskGroup() as group:
        waiting = group.create_task(wait_once())
        await asyncio.sleep(0.05)
        notifier.publish("c1")

    assert waiting.done()


async def test_notifier_times_out_without_events():
    notifier = AsyncioKeyedNotifier()

    # 超时是"回去查一次表"，不是错误：只要它别挂住、也别留下等待者。
    await asyncio.wait_for(notifier.wait("c1", 0.05), timeout=1.0)

    assert notifier._waiters == {}


async def test_adoption_wakes_the_stream_without_polling(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        notifier = AsyncioKeyedNotifier()
        services = build_conversation_services(database, events=notifier)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        await services.messages.accept_message(
            conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
        )
        store = SQLiteReplyJobStore(database)
        source = ReplyJobSource(store)
        claimed = await source.claim((await source.scan(10))[0])
        executor = build_executor(store, StubReplyWriter("我在"), build_input_processor(), events=notifier)

        async def adopt_soon() -> None:
            await asyncio.sleep(0.05)
            await executor.execute(claimed)

        # 轮询间隔故意设成 5 秒：能在 0.05 秒后醒，说明是通知叫醒的。
        stream = EventStream(
            services.events, conversation.conversation_id, 0,
            polling_interval=5.0,
        )
        async with asyncio.TaskGroup() as group:
            group.create_task(adopt_soon())
            frames = await asyncio.wait_for(first_frames(stream, 2), timeout=2.0)

    assert frames[-1].event == "reply_completed"


@pytest.mark.parametrize("kind", ["reply_cancelled", "reply_completed"])
async def test_runtime_wakes_waiting_stream(tmp_path, monkeypatch, kind):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services, runtime = build_conversation_runtime(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        cid = conversation.conversation_id
        await services.messages.accept_message(cid, MessageCommand(request_id="r1", content="在吗"))
        waiting = asyncio.Event()
        wait_for_events = services.events.wait_for_events

        async def observe_wait(key, seconds):
            waiting.set()
            await wait_for_events(key, seconds)

        monkeypatch.setattr(services.events, "wait_for_events", observe_wait)
        stream = EventStream(services.events, cid, 0, polling_interval=30.0)
        # 等流完成首次空查询再触发事件，排除靠补读或轮询通过的情况。
        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            frames = group.create_task(first_frames(stream, 2))
            await waiting.wait()
            if kind == "reply_cancelled":
                cancelled = await services.messages.cancel_reply(cid)
                assert (await frames)[-1].id == str(cancelled.event_id)
            else:
                reply = ReplyService(build_input_processor(), StubReplyWriter("我在"))
                async with runtime.build_dispatcher(reply, timeout_seconds=5, polling_interval=0.1):
                    await frames

    assert frames.result()[-1].event == kind


class _StreamStopped(Exception):
    """在"等通知"这一步停掉生成器。"""


class _StoppingNotifier(AsyncioKeyedNotifier):
    """记下被哪个键等到，然后停下来。

    流读取完事件后进入等待，即可核对传给服务的对话标识。
    """

    def __init__(self) -> None:
        super().__init__()
        self.waits: list[str] = []

    async def wait(self, key: str, timeout: float) -> bool:
        self.waits.append(key)
        raise _StreamStopped


async def test_stream_route_waits_through_the_event_service(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        notifier = _StoppingNotifier()
        services = build_conversation_services(database, events=notifier)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        app = create_app()
        app.state.container = stub_container(event_service=services.events)
        # 直接调路由函数：依赖注入换成实测的容器，剩下的路径和线上一样。
        request = Request({"type": "http", "app": app, "headers": []})
        response = await stream_events(conversation.conversation_id, get_event_service(request), request, after=0)
        frames = response.body_iterator

        await anext(frames)  # 首帧只有 retry
        with pytest.raises(_StreamStopped):
            await asyncio.wait_for(anext(frames), timeout=1.0)

    assert notifier.waits == [conversation.conversation_id]


async def test_stream_frame_carries_the_same_body_as_the_rest_endpoint(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, event = await seed_event(database)
        async with open_client(database) as client:
            response = await client.get(
                f"/api/v1/conversations/{conversation_id}/events"
                f"?after={event.event_id - 1}&limit=1"
            )
        frame = to_server_event(ConversationEventResponse.model_validate(event))

    assert response.status_code == 200
    # 推送和补读是同一个响应模型：字段和时间格式都一致。
    assert response.json()["next_cursor"] == event.event_id
    assert set(json.loads(frame.data)) == {
        "event_id", "turn_id", "message_id", "kind", "payload", "created_at",
    }
    assert json.loads(frame.data) == response.json()["items"][0]
