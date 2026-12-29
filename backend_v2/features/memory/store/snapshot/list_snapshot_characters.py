"""列出已建立记忆目录快照、需要参与定期快照历史清理的角色标识。

由 `SQLiteMemoryStore.list_character_ids_with_snapshots()` 调用，供后台清理任务
遍历所有 `current_version > 0` 的角色。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..orm_models import MemorySnapshotVersionRow


class SnapshotCharacterListing:
    """列出已建立记忆目录快照的角色标识。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次只读查询使用的异步会话。

        Args:
            session: 由仓储管理的只读异步会话。
        """
        self._session = session

    async def run(self) -> tuple[str, ...]:
        """返回所有 `current_version > 0` 的角色标识。

        Returns:
            按角色标识升序排列的角色标识元组。
        """
        rows = (await self._session.execute(
            select(MemorySnapshotVersionRow.character_id)
            .where(MemorySnapshotVersionRow.current_version > 0)
            .order_by(MemorySnapshotVersionRow.character_id.asc())
        )).scalars().all()
        return tuple(rows)
