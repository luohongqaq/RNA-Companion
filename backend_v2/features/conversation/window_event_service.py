"""向消费者提供封存事件的读取、确认和退避能力。

应用装配时注入这些方法。事件的查询与更新留在对话仓储，消费方提交自己的事务后才确认。
"""

from contracts.conversation import WindowSealedEvent
from .conversation_store import ConversationStore


class WindowEventService:
    """交付已封存窗口，允许消费者幂等重试。"""

    def __init__(self, store: ConversationStore) -> None:
        """接入封存事件所属的对话仓储。

        Args:
            store: 维护对话和封存事件的仓储。
        """
        self._store = store

    async def list_pending_events(self, limit: int) -> tuple[WindowSealedEvent, ...]:
        """读取到期的封存事件。

        Args:
            limit: 本批最多返回的事件数。

        Returns:
            按可交付顺序排列的事件，每个角色最多返回最早的一条。

        Raises:
            ValueError: 批量上限小于一。
        """
        if limit < 1:
            raise ValueError("封存事件批量必须大于零")
        return await self._store.list_pending_events(limit)

    async def ensure_event(self, event_id: str) -> None:
        """确认已经完成登记的窗口。

        Args:
            event_id: 封存事件标识，与来源窗口标识相同。
        """
        return await self._store.ensure_event(event_id)

    async def defer_event(self, event_id: str, error_code: str) -> None:
        """按错误类型记录交付失败并退避。

        Args:
            event_id: 封存事件标识，与来源窗口标识相同。
            error_code: 本次交付失败的错误类型。
        """
        return await self._store.defer_event(event_id, error_code)
