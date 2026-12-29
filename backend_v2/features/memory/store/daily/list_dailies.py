"""按归属日期倒序分页列出指定角色的正式日记。

只读取 `memory_dailies` 主表元数据，不触碰大体积正文版本表；多取一条判断
是否还有下一页，游标编解码由 `MemoryQueryService` 负责。
"""

from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import DailyMemoryListItem

from ..orm_models import MemoryDailyRow


class DailyMemoryListing:
    """按归属日期从晚到早取一页正式日记摘要。"""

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
        cursor: tuple[date, str] | None = None,
    ) -> tuple[tuple[DailyMemoryListItem, ...], bool]:
        """按日期倒序查询一页正式日记。

        Args:
            character_id: 所属角色标识。
            limit: 本页最多返回的日记篇数。
            cursor: 上一页末条的 `(memory_date, document_id)`，首轮为 None。

        Returns:
            `(本页日记摘要元组, 是否还有下一页)`。
        """
        daily = MemoryDailyRow
        stmt = select(daily).where(daily.character_id == character_id)
        if cursor is not None:
            cursor_date, cursor_id = cursor
            stmt = stmt.where(or_(
                daily.memory_date < cursor_date,
                (daily.memory_date == cursor_date) & (daily.document_id < cursor_id),
            ))
        rows = (
            await self._session.scalars(
                stmt.order_by(daily.memory_date.desc(), daily.document_id.desc()).limit(limit + 1)
            )
        ).all()
        has_more = len(rows) > limit
        items = tuple(
            DailyMemoryListItem(
                document_id=row.document_id,
                memory_date=row.memory_date,
                title=row.title,
                revision=row.current_revision,
                updated_at=row.updated_at,
            )
            for row in rows[:limit]
        )
        return items, has_more
