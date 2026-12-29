"""处理对话事件的 HTTP 补读和 SSE 续传。

两个入口按同一响应模型读取事件属性，使用事件标识推进游标。事件服务负责
读库和等待通知，这里解析续传请求头并组织数据帧、重连间隔和心跳。
"""

from collections.abc import AsyncIterator
from typing import Annotated

from anyio import CancelScope
from fastapi import APIRouter, Depends, Query, Request
from sse_starlette import EventSourceResponse, ServerSentEvent

from app.dependencies import get_event_service
from app.schemas.event import ConversationEventPageResponse, ConversationEventResponse
from features.conversation import EventService


router = APIRouter(prefix="/api/v1/conversations", tags=["角色对话"])
Service = Annotated[EventService, Depends(get_event_service)]
PAGE_LIMIT_MAX = EventService.MAX_PAGE_SIZE

# 轮询间隔：表是跨进程唯一真相，所以不用内存事件总线。
SSE_POLLING_INTERVAL = 0.4
# 心跳间隔：事件源空闲时由 EventSourceResponse 发注释帧，不推进客户端的游标。
PING_SECONDS = 15
# 断线后多久重连：作为首帧下发给浏览器，覆盖各家默认值的差异。
RETRY_MILLISECONDS = 3000
# 补读接口一页默认多少条；上限沿用 conversation 的 PAGE_LIMIT_MAX。
EVENT_PAGE_DEFAULT = EventService.DEFAULT_PAGE_SIZE


def to_server_event(event: ConversationEventResponse) -> ServerSentEvent:
    """把一条事件转成 SSE 帧。

    Args:
        event: 事件。

    Returns:
        带 id、event、data 的帧；id 就是续传游标。
    """
    # 正文的字段和补读接口用同一个响应模型：两条出口不会各改各的。
    data = event.model_dump_json()
    return ServerSentEvent(data=data, event=event.kind, id=str(event.event_id))


class EventStream:
    """把一个对话的事件按游标持续推出去。

    Args:
        service: 事件服务。
        conversation_id: 对话标识。
        after_event_id: 从哪条之后开始；0 表示从头补发。
        polling_interval: 轮询间隔，也是等通知的超时。
    """

    def __init__(
        self,
        service: EventService,
        conversation_id: str,
        after_event_id: int,
        *,
        polling_interval: float = SSE_POLLING_INTERVAL,
    ) -> None:
        """保存对话标识与补读游标，供事件流从上次位置继续推送。"""
        self._service = service
        self._conversation_id = conversation_id
        self._cursor = after_event_id
        self._polling_interval = polling_interval

    async def frames(self) -> AsyncIterator[ServerSentEvent]:
        """按顺序产出事件帧。

        Yields:
            事件帧；空闲时什么都不产出，心跳由 EventSourceResponse 负责。
        """
        # 首帧只带 retry：告诉浏览器断线后 3 秒重连。
        yield ServerSentEvent(retry=RETRY_MILLISECONDS)
        while True:
            # 客户端断开时，先让当前补读释放数据库会话。
            with CancelScope(shield=True):
                events = await self._service.list_events(
                    self._conversation_id, self._cursor, PAGE_LIMIT_MAX,
                )
            for event in events:
                response = ConversationEventResponse.model_validate(event)
                self._cursor = response.event_id
                yield to_server_event(response)

            if not events:
                # 有通知就立刻醒，没有就等到超时再查一次：
                # 别的进程写的事件不会经过本进程的通知器，所以必须留轮询。
                await self._service.wait_for_events(self._conversation_id, self._polling_interval)


@router.get("/{conversation_id}/events", response_model=ConversationEventPageResponse)
async def list_events(
    conversation_id: str,
    service: Service,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=PAGE_LIMIT_MAX)] = EVENT_PAGE_DEFAULT,
) -> ConversationEventPageResponse:
    """按游标读事件，用于 SSE 断线后的补读。

    Args:
        conversation_id: 对话标识。
        service: 事件服务。
        after: 只返回这个事件标识之后的；0 表示从头。
        limit: 最多返回几条。

    Returns:
        事件列表和下一页游标。

    Raises:
        NotFoundError: 对话不存在。
    """
    events = await service.list_events(conversation_id, after, limit)
    next_cursor = None if len(events) < limit else events[-1].event_id
    return ConversationEventPageResponse.model_validate({"items": events, "next_cursor": next_cursor})


@router.get("/{conversation_id}/events/stream")
async def stream_events(
    conversation_id: str,
    service: Service,
    request: Request,
    after: Annotated[int | None, Query(ge=0)] = None,
) -> EventSourceResponse:
    """持续推送事件；断线重连带回最后收到的事件标识即可续传。

    Args:
        conversation_id: 对话标识。
        service: 事件服务。
        request: 当前请求，事件源用它发现客户端断开。
        after: 从哪条事件之后开始；不传时用 Last-Event-ID 头。

    Returns:
        text/event-stream 响应。
    """
    cursor = after if after is not None else _last_event_id(request)
    # 客户端断开、心跳、帧分隔都由 EventSourceResponse 处理；
    # 心跳是注释帧，不会改动客户端的 Last-Event-ID。
    return EventSourceResponse(
        EventStream(service, conversation_id, cursor).frames(),
        ping=PING_SECONDS,
    )


def _last_event_id(request: Request) -> int:
    """从 Last-Event-ID 头取续传游标。

    Args:
        request: 当前请求。

    Returns:
        游标；头缺失或不是数字时按 0 处理（从头补发）。
    """
    raw = request.headers.get("last-event-id", "")
    return int(raw) if raw.isdigit() else 0
