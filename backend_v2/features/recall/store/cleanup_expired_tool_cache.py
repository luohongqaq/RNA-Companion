"""按快照可读版本下限批量删除不再需要的旧版本工具缓存。

由 `SQLiteRecallStore.cleanup_expired_tool_cache()` 调用；当角色的记忆快照清理推进
`oldest_available_version` 后，同步清理低于该版本的缓存行。
"""

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from .orm_models import RecallToolCacheRow


class ExpiredToolCacheCleanup:
    """按快照可读版本下限批量删除不再需要的旧版本工具缓存。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次写事务使用的异步会话。

        Args:
            session: 由仓储管理的异步写会话。
        """
        self._session = session

    async def run(self, character_id: str, *, min_snapshot_version: int) -> int:
        """删除角色低于指定快照版本号的全部工具缓存行。

        Args:
            character_id: 所属角色标识。
            min_snapshot_version: 需保留的最小快照版本号，严格小于该版本的缓存将被清理。

        Returns:
            本次删除的缓存行数。
        """
        row = RecallToolCacheRow
        result = await self._session.execute(
            delete(row).where(
                row.character_id == character_id,
                row.snapshot_version < min_snapshot_version,
            )
        )
        return int(result.rowcount or 0)
