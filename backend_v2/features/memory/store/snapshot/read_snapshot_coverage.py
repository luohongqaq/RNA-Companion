"""在指定目录快照版本下聚合统计角色三类正式记忆的数量与日期覆盖范围。

由 `SQLiteMemoryStore.read_snapshot_coverage()` 调用，为在线召回 `MEMORY_TIME_COVERAGE`
提供单次只读分组聚合查询。已绑定到主题的事件卡（`linked_topic_id IS NOT NULL`）
不计入独立事件卡数量，与独立事件目录口径保持一致。
"""

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import MemorySnapshotCoverage

from ..orm_models import MemorySnapshotRow
from .snapshot_reader import SnapshotReader


class SnapshotCoverageReading:
    """按固定快照版本聚合统计角色的日记、独立事件卡与主题覆盖范围。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次只读查询使用的异步会话。

        Args:
            session: 由仓储管理的只读异步会话。
        """
        self._session = session

    async def run(self, character_id: str, snapshot_version: int) -> MemorySnapshotCoverage:
        """读取固定快照下三类可见正式记忆的计数与最早/最晚日期。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号（0 表示角色尚无任何正式记忆）。

        Returns:
            三类正式记忆的数量与日期覆盖摘要。
        """
        if snapshot_version == 0:
            return MemorySnapshotCoverage(character_id=character_id, snapshot_version=0)

        await SnapshotReader(self._session).ensure_readable(character_id, snapshot_version)

        row = MemorySnapshotRow
        rows = (await self._session.execute(
            select(
                row.memory_type,
                func.count(),
                func.min(row.memory_date),
                func.max(row.memory_date),
            )
            .where(
                row.character_id == character_id,
                row.valid_from <= snapshot_version,
                or_(row.valid_until.is_(None), row.valid_until > snapshot_version),
                row.linked_topic_id.is_(None),
            )
            .group_by(row.memory_type)
        )).all()

        stats = {memory_type: (int(count), earliest, latest) for memory_type, count, earliest, latest in rows}
        daily_count, daily_earliest, daily_latest = stats.get("daily", (0, None, None))
        event_count, event_earliest, event_latest = stats.get("event", (0, None, None))
        topic_count, _, _ = stats.get("topic", (0, None, None))

        return MemorySnapshotCoverage(
            character_id=character_id,
            snapshot_version=snapshot_version,
            daily_count=daily_count,
            daily_earliest_date=daily_earliest,
            daily_latest_date=daily_latest,
            event_count=event_count,
            event_earliest_date=event_earliest,
            event_latest_date=event_latest,
            topic_count=topic_count,
        )
