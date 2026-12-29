"""为事件补读和 SSE 订阅提供分页查询与通知等待。

路由传入最后收到的事件编号，服务限制每页条数后交给仓储读取。
读会话结束后再等待新事件，续传请求头和 SSE 帧由路由处理。
"""

import asyncio

from shared.signals import KeyedNotifier

from contracts.conversation import ConversationEvent
from .conversation_store import ConversationStore
from .domain.pagination import EVENT_PAGE_DEFAULT, PAGE_LIMIT_MAX, clamp_page_limit


class EventService:
    """按游标读取事件，通过进程内通知提前结束轮询等待。"""

    DEFAULT_PAGE_SIZE = EVENT_PAGE_DEFAULT
    MAX_PAGE_SIZE = PAGE_LIMIT_MAX

    def __init__(self, conversation_store: ConversationStore, events: KeyedNotifier | None) -> None:
        """接入事件查询仓储和可选的通知器。"""
        self._conversation_store = conversation_store
        self._events = events

    async def list_events(
        self, conversation_id: str, after_event_id: int, limit: int,
    ) -> list[ConversationEvent]:
        """按游标读事件。

        Args:
            conversation_id: 对话标识。
            after_event_id: 只返回这个标识之后的事件；0 表示从头。
            limit: 最多返回几条。

        Returns:
            事件列表，按 event_id 递增。
        """
        return await self._conversation_store.list_events(
            conversation_id, after_event_id, clamp_page_limit(limit),
        )

    async def wait_for_events(self, conversation_id: str, seconds: float) -> None:
        """等待本进程的事件通知，或在轮询间隔到期时返回。"""
        if self._events is None:
            await asyncio.sleep(seconds)
        else:
            await self._events.wait(conversation_id, seconds)
