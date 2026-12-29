"""按失效时间和安全版本边界分批清理角色记忆目录的历史区间。

清理只删除 `memory_snapshots` 中已关闭且超过保留窗口的历史区间，不触碰正式正文表。
删除与推进 `oldest_available_version` 在同一写事务中完成，按 `valid_until` 升序分批，
确保仍被旧召回依赖或尚未超过保护期的快照版本始终完整可读。
"""

from datetime import datetime, timedelta

from sqlalchemy import delete, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import SnapshotCleanupResult
from shared.time import BackendTime

from ..orm_models import MemorySnapshotRow, MemorySnapshotVersionRow


class SnapshotHistoryCleanup:
    """在单次写事务内安全回收指定角色的可清理目录历史区间。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次清理使用的异步写会话。

        Args:
            session: 由仓储管理的异步写会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        *,
        safe_version_bound: int,
        now: datetime,
        retention: timedelta,
        batch_size: int = 500,
    ) -> SnapshotCleanupResult:
        """分批删除安全边界内且失效超过保留期的区间，并推进可读版本下限。

        Args:
            character_id: 所属角色标识。
            safe_version_bound: 允许清理的最大结束版本（由当前版本与活跃依赖取较小值）。
            now: 当前 UTC 时间。
            retention: 快照服务指定的最小保留时长，恰好达到时仍保留。
            batch_size: 本次最多删除的区间行数。

        Returns:
            本次删除行数及更新后的最早可读版本号。
        """
        versions = await self._session.get(MemorySnapshotVersionRow, character_id)
        if versions is None:
            return SnapshotCleanupResult(character_id=character_id, deleted_rows=0, oldest_available_version=0)

        bound = min(versions.current_version, safe_version_bound)
        if bound <= 0 or batch_size <= 0:
            return SnapshotCleanupResult(
                character_id=character_id,
                deleted_rows=0,
                oldest_available_version=versions.oldest_available_version,
            )

        cutoff = BackendTime.utc(now) - retention
        snapshot = MemorySnapshotRow
        candidates = (await self._session.execute(
            select(snapshot.memory_type, snapshot.document_id, snapshot.valid_from, snapshot.valid_until)
            .where(
                snapshot.character_id == character_id,
                snapshot.valid_until.is_not(None),
                snapshot.valid_until <= bound,
                snapshot.invalidated_at < cutoff,
            )
            .order_by(snapshot.valid_until.asc(), snapshot.invalidated_at.asc(), snapshot.document_id.asc())
            .limit(batch_size)
        )).all()

        if not candidates:
            return SnapshotCleanupResult(
                character_id=character_id,
                deleted_rows=0,
                oldest_available_version=versions.oldest_available_version,
            )

        keys = [(row.memory_type, row.document_id, row.valid_from) for row in candidates]
        max_deleted_until = max(row.valid_until for row in candidates)
        result = await self._session.execute(
            delete(snapshot).where(
                snapshot.character_id == character_id,
                tuple_(snapshot.memory_type, snapshot.document_id, snapshot.valid_from).in_(keys),
            )
        )
        deleted = int(result.rowcount or 0)
        if deleted > 0 and max_deleted_until > versions.oldest_available_version:
            versions.oldest_available_version = max_deleted_until
        return SnapshotCleanupResult(
            character_id=character_id,
            deleted_rows=deleted,
            oldest_available_version=versions.oldest_available_version,
        )
