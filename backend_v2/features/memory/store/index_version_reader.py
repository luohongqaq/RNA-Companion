"""按角色、记忆池和事件卡状态读取正式版本键。

召回服务读取 SQLite 当前版本指针，向量仓储使用对应的版本键过滤候选。
"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.event.card import CardState
from ..domain.index_representation import version_key
from .orm_models import MemoryEventCardRow, MemoryTopicRow


class IndexVersionReader:
    """在仓储提供的会话内读取事件卡和主题的向量版本键。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定仓储提供的会话。"""
        self._session = session

    async def events(self, character_id: str, state: CardState, pools: Sequence[str]) -> tuple[str, ...]:
        """查询可参与本次召回的正式事件卡版本。

        Args:
            character_id: 查询所属角色。
            state: 区分暂存卡和已绑定主题的事件卡。
            pools: 允许检索的记忆池。

        Returns:
            可直接用于向量过滤的版本键，不包含未发布候选。
        """
        card = MemoryEventCardRow
        rows = await self._session.execute(
            select(card.card_id, card.current_revision).where(
                card.character_id == character_id, card.state == state.value, card.pool.in_(pools),
                card.current_revision.is_not(None),
            )
        )
        return tuple(version_key(cid, revision) for cid, revision in rows)

    async def topics(self, character_id: str, pools: Sequence[str]) -> tuple[str, ...]:
        """查询可参与本次召回的正式主题版本。

        Args:
            character_id: 查询所属角色。
            pools: 允许检索的记忆池。

        Returns:
            由主题标识与当前正式版本号组成的过滤键。
        """
        topic = MemoryTopicRow
        rows = await self._session.execute(
            select(topic.topic_id, topic.current_revision)
            .where(topic.character_id == character_id, topic.pool.in_(pools))
        )
        return tuple(version_key(tid, revision) for tid, revision in rows)
