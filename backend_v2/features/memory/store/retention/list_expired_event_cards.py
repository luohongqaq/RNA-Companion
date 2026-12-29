"""按临界活跃日查询热池中已跨过冷却线的可遗忘独立事件卡标识。

由 `SQLiteMemoryStore.list_expired_forgettable_event_card_ids()` 调用，
只扫描获知日严格早于临界活跃日的候选卡片。
"""

from datetime import date

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from ...domain.event.card import CardState
from ..orm_models import MemoryEventCardRow


class ExpiredEventCardListing:
    """按临界活跃日精准查询热池中已跨过冷却线的可遗忘独立事件卡标识。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定由仓储管理的只读异步会话。

        Args:
            session: 当前只读会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        *,
        cutoff_date: date,
    ) -> tuple[str, ...]:
        """只返回获知日严格早于 `cutoff_date` 的热池可遗忘独立事件卡。

        Args:
            character_id: 所属角色标识。
            cutoff_date: 最近第 24 个用户活跃日（后端当地日期）。

        Returns:
            按 `card_id` 升序排列的到期候选卡片标识元组。
        """
        cutoff_utc = BackendTime.utc(BackendTime.local(cutoff_date))
        card = MemoryEventCardRow
        rows = (await self._session.scalars(
            select(card.card_id)
            .where(
                card.character_id == character_id,
                card.pool == "hot",
                card.state == CardState.STAGED.value,
                card.linked_topic_id.is_(None),
                card.forgetfulness == 1,
                or_(
                    card.acquire_date < cutoff_date,
                    and_(card.acquire_date.is_(None), card.created_at < cutoff_utc),
                ),
            )
            .order_by(card.card_id.asc())
        )).all()
        return tuple(rows)
