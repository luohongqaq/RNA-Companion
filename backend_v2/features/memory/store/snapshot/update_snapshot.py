"""在正式发布事务内维护角色记忆目录的左闭右开版本区间。

由 Daily、Event、Topic 发布脚本以及后续编辑或撤下流程复用，与调用方共用同一
SQLite 写会话和事务。只有发生实际可见内容、排序或关联映射变化时才原子递增
角色目录版本，并同步关闭受影响的旧区间、追加新区间。
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError
from shared.time import BackendTime

from ...domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from ..orm_models import MemorySnapshotRow


class SnapshotUpdating:
    """在现有数据库写事务中按变化项增量推进角色目录版本。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定与发布方共用的异步写会话。

        Args:
            session: 当前正式发布的数据库写会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        changes: Sequence[MemorySnapshotChange],
        now: datetime,
    ) -> int | None:
        """合并同文档多次变化，仅在存在实质变动时原子推进目录版本并落库。

        Args:
            character_id: 所属角色标识。
            changes: 本次事务涉及的文档目标状态列表。
            now: 统一的发布时间（UTC）。

        Returns:
            推进后的新目录版本号；若无任何可见或映射变化则返回 None。

        Raises:
            StoredPayloadError: 关闭旧区间时预期更新行数不符，触发整笔事务回滚。
        """
        if not changes:
            return None
        utc_now = BackendTime.utc(now)

        # 合并同一事务内对同一文档的多次变更，保留最终状态。
        merged: dict[tuple[SnapshotMemoryType, str], MemorySnapshotChange] = {}
        for item in changes:
            merged[(item.memory_type, item.document_id)] = item

        # 若本次撤下了某些主题，同步关闭指向这些主题的活跃事件映射，避免留下悬空指向。
        removed_topics = {
            document_id for (memory_type, document_id), item in merged.items()
            if memory_type is SnapshotMemoryType.TOPIC and item.revision is None
        }
        if removed_topics:
            dangling = (await self._session.scalars(
                select(MemorySnapshotRow).where(
                    MemorySnapshotRow.character_id == character_id,
                    MemorySnapshotRow.memory_type == SnapshotMemoryType.EVENT.value,
                    MemorySnapshotRow.valid_until.is_(None),
                    MemorySnapshotRow.linked_topic_id.in_(removed_topics),
                )
            )).all()
            for row in dangling:
                key = (SnapshotMemoryType.EVENT, row.document_id)
                if key not in merged:
                    merged[key] = MemorySnapshotChange(SnapshotMemoryType.EVENT, row.document_id, revision=None)

        # 批量读取本次涉及文档的当前活跃区间，比较是否真正发生变化。
        current_by_key = await self._load_active(character_id, merged)
        effective: list[tuple[MemorySnapshotRow | None, MemorySnapshotChange]] = []
        for key, change in merged.items():
            old = current_by_key.get(key)
            if self._is_effective(old, change, utc_now):
                effective.append((old, change))

        if not effective:
            return None

        # 在数据库内原子递增目录版本，禁止在事务外读旧值加一。
        version = await self._next_version(character_id, utc_now)
        snapshot = MemorySnapshotRow
        for old, change in effective:
            if old is not None:
                result = await self._session.execute(
                    update(snapshot).where(
                        snapshot.character_id == character_id,
                        snapshot.memory_type == change.memory_type.value,
                        snapshot.document_id == change.document_id,
                        snapshot.valid_until.is_(None),
                    ).values(valid_until=version, invalidated_at=utc_now)
                )
                if result.rowcount != 1:
                    raise StoredPayloadError(
                        f"关闭目录区间失败：{change.memory_type.value}/{change.document_id} "
                        f"预期更新 1 行，实际 {result.rowcount} 行"
                    )
            if change.revision is not None:
                self._session.add(MemorySnapshotRow(
                    character_id=character_id,
                    memory_type=change.memory_type.value,
                    document_id=change.document_id,
                    revision=change.revision,
                    valid_from=version,
                    valid_until=None,
                    invalidated_at=None,
                    linked_topic_id=change.linked_topic_id,
                    memory_date=change.memory_date,
                    updated_at=BackendTime.utc(change.updated_at or utc_now),
                ))
        await self._session.flush()
        return version

    async def _load_active(
        self,
        character_id: str,
        merged: dict[tuple[SnapshotMemoryType, str], MemorySnapshotChange],
    ) -> dict[tuple[SnapshotMemoryType, str], MemorySnapshotRow]:
        """按记忆类型分组查询涉及文档的当前活跃目录行。

        Args:
            character_id: 所属角色标识。
            merged: 已合并同文档多次变更的目标状态映射。

        Returns:
            以 `(memory_type, document_id)` 为键的当前活跃区间行映射。
        """
        by_type: dict[SnapshotMemoryType, list[str]] = {}
        for memory_type, document_id in merged:
            by_type.setdefault(memory_type, []).append(document_id)

        result: dict[tuple[SnapshotMemoryType, str], MemorySnapshotRow] = {}
        snapshot = MemorySnapshotRow
        for memory_type, document_ids in by_type.items():
            rows = (await self._session.scalars(
                select(snapshot).where(
                    snapshot.character_id == character_id,
                    snapshot.memory_type == memory_type.value,
                    snapshot.document_id.in_(document_ids),
                    snapshot.valid_until.is_(None),
                )
            )).all()
            for row in rows:
                result[(memory_type, row.document_id)] = row
        return result

    @staticmethod
    def _is_effective(
        old: MemorySnapshotRow | None,
        change: MemorySnapshotChange,
        utc_now: datetime,
    ) -> bool:
        """判断目标状态相对当前活跃行是否产生可见、排序或映射变化。

        Args:
            old: 当前活跃目录行，文档首次入目录时为 None。
            change: 本次事务计算出的目标状态。
            utc_now: 统一的发布时间（UTC）。

        Returns:
            需要滚动版本区间时返回 True，无实质变化时返回 False。
        """
        if change.revision is None:
            return old is not None
        if old is None:
            return True
        if old.revision != change.revision or old.linked_topic_id != change.linked_topic_id:
            return True
        if old.memory_date != change.memory_date:
            return True
        # 仅独立主题按 updated_at 排序；事件映射行或日期排序项不因纯时间戳刷新推进目录版本。
        if change.memory_type is SnapshotMemoryType.TOPIC:
            target_updated = BackendTime.utc(change.updated_at or utc_now)
            if BackendTime.utc(old.updated_at) != target_updated:
                return True
        return False

    async def _next_version(self, character_id: str, utc_now: datetime) -> int:
        """原子递增角色目录版本号，首次发布时自动从 0 建起并推进到 1。

        Args:
            character_id: 所属角色标识。
            utc_now: 统一的发布时间（UTC）。

        Returns:
            本次事务原子分配到的新目录版本号。
        """
        row = (await self._session.execute(
            text(
                "INSERT INTO memory_snapshot_versions "
                "(character_id, current_version, oldest_available_version, updated_at) "
                "VALUES (:character_id, 1, 0, :now) "
                "ON CONFLICT(character_id) DO UPDATE SET "
                "current_version = current_version + 1, "
                "updated_at = excluded.updated_at "
                "RETURNING current_version"
            ),
            {"character_id": character_id, "now": utc_now.isoformat()},
        )).one()
        return int(row[0])
