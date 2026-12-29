"""按更新时间倒序分页列出指定角色的正式主题。

只读取 `memory_topics` 主表元数据，同时间戳按 `topic_id` 倒序保序；多取一条判断
是否还有下一页，游标编解码由 `MemoryQueryService` 负责。
"""

from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import TopicMemoryListItem

from ..orm_models import MemoryTopicRow


class TopicMemoryListing:
    """按更新时间从新到旧取一页正式主题摘要。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        limit: int,
        *,
        cursor: tuple[datetime, str] | None = None,
    ) -> tuple[tuple[TopicMemoryListItem, ...], bool]:
        """按更新时间倒序查询一页正式主题。

        Args:
            character_id: 所属角色标识。
            limit: 本页最多返回的主题个数。
            cursor: 上一页末条的 `(updated_at, topic_id)`，首轮为 None。

        Returns:
            `(本页主题摘要元组, 是否还有下一页)`。
        """
        topic = MemoryTopicRow
        stmt = select(topic).where(topic.character_id == character_id)
        if cursor is not None:
            cursor_updated_at, cursor_id = cursor
            stmt = stmt.where(or_(
                topic.updated_at < cursor_updated_at,
                (topic.updated_at == cursor_updated_at) & (topic.topic_id < cursor_id),
            ))
        rows = (
            await self._session.scalars(
                stmt.order_by(topic.updated_at.desc(), topic.topic_id.desc()).limit(limit + 1)
            )
        ).all()
        has_more = len(rows) > limit
        items = tuple(
            TopicMemoryListItem(
                document_id=row.topic_id,
                title=row.name,
                revision=row.current_revision,
                updated_at=row.updated_at,
            )
            for row in rows[:limit]
        )
        return items, has_more
