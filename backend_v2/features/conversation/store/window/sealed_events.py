"""在封存事务内记录交付事件，并按角色顺序查询待处理窗口。

窗口标识唯一，确认后保留记录供排查。同角色较早的事件在退避时仍挡住后继，
防止同日续写顺序颠倒。其他角色可以继续交付。登记事实只为选中的窗口计算。
"""

from datetime import datetime, timedelta

from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from contracts.conversation import WindowSealedEvent
from ..orm_models import ConversationRow, WindowRow, WindowSealedEventRow
from .list_sealed_windows import SealedWindowListing


class SealedEvents:
    """共用对话仓储开启的事务，登记和确认分属两次提交。"""

    def __init__(self, session: AsyncSession) -> None:
        """保存当前数据库会话。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def record(self, window: WindowRow, now: datetime) -> None:
        """为已封存窗口写入事件，提交由外层封存事务负责。

        Args:
            window: 本次事务中已完成封存的窗口行。
            now: 本次操作的时间。
        """
        character_id = await self._session.scalar(select(ConversationRow.character_id).where(
            ConversationRow.conversation_id == window.conversation_id,
        ))
        self._session.add(WindowSealedEventRow(
            window_id=window.window_id, character_id=character_id, created_at=now, available_at=now,
        ))

    async def pending(self, now: datetime, limit: int) -> tuple[WindowSealedEvent, ...]:
        """只选每个角色最早的未确认事件，领取下一批前先确认上一批。

        Args:
            now: 本次操作的时间。
            limit: 本批最多返回的事件数。

        Returns:
            已到交付时间且没有更早未确认事件的窗口事件。
        """
        event = WindowSealedEventRow
        earlier = aliased(event)
        blocked = select(earlier.window_id).where(
            earlier.character_id == event.character_id,
            earlier.acknowledged_at.is_(None),
            tuple_(earlier.created_at, earlier.window_id) < tuple_(event.created_at, event.window_id),
        ).exists()
        # 每个角色只返回队首，批次未满也可能有被队首挡住的后续窗口。
        later = aliased(event)
        has_due_successor = select(later.window_id).where(
            later.character_id == event.character_id,
            later.acknowledged_at.is_(None),
            later.available_at <= now,
            tuple_(later.created_at, later.window_id) > tuple_(event.created_at, event.window_id),
        ).exists()
        rows = await self._session.execute(
            select(event.window_id, event.character_id, WindowRow.conversation_id,
                   WindowRow.predecessor_window_id, WindowRow.sealed_at,
                   has_due_successor.label("has_due_successor"))
            .select_from(event).join(WindowRow, WindowRow.window_id == event.window_id)
            .where(event.acknowledged_at.is_(None), event.available_at <= now, ~blocked)
            .order_by(event.available_at, event.created_at, event.window_id).limit(limit)
        )
        windows = rows.all()
        facts = await SealedWindowListing(self._session).read_facts(windows)
        return tuple(
            WindowSealedEvent(item, has_due_successor=window.has_due_successor)
            for window, item in zip(windows, facts, strict=True)
        )

    async def ensure(self, event_id: str, now: datetime) -> None:
        """重复确认不覆盖首次确认时间。

        Args:
            event_id: 封存事件标识，与来源窗口标识相同。
            now: 本次操作的时间。
        """
        row = WindowSealedEventRow
        await self._session.execute(update(row).where(
            row.window_id == event_id, row.acknowledged_at.is_(None),
        ).values(acknowledged_at=now, last_error=None))

    async def defer(self, event_id: str, error_code: str, now: datetime) -> None:
        """按失败次数延迟交付，最长一小时，只保留错误类型。

        Args:
            event_id: 封存事件标识，与来源窗口标识相同。
            error_code: 本次交付失败的错误类型。
            now: 本次操作的时间。
        """
        row = await self._session.get(WindowSealedEventRow, event_id)
        if row is None or row.acknowledged_at is not None:
            return
        delay = min(60 * 2 ** min(row.failure_count, 6), 3600)
        row.failure_count += 1
        row.available_at = now + timedelta(seconds=delay)
        row.last_error = error_code
