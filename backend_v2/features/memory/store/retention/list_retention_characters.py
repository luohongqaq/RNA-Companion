"""列出当前存在可遗忘热池独立事件卡的角色标识。

由 `SQLiteMemoryStore.list_retention_character_ids()` 调用，供留存冷却服务
快速定位需要计算临界活跃日的角色，避免空角色反复查库。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...domain.event.card import CardState
from ..orm_models import MemoryEventCardRow


class RetentionCharacterListing:
    """列出当前存在可遗忘热池独立事件卡的角色标识。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定由仓储管理的只读异步会话。

        Args:
            session: 当前只读会话。
        """
        self._session = session

    async def run(self) -> tuple[str, ...]:
        """按角色标识升序返回拥有可遗忘热池独立事件卡的角色列表。

        Returns:
            去重且升序排列的角色标识元组。
        """
        card = MemoryEventCardRow
        rows = (await self._session.scalars(
            select(card.character_id)
            .where(
                card.pool == "hot",
                card.state == CardState.STAGED.value,
                card.linked_topic_id.is_(None),
                card.forgetfulness == 1,
            )
            .distinct()
            .order_by(card.character_id.asc())
        )).all()
        return tuple(rows)
