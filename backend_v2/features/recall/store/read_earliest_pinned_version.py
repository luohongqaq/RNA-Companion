"""查询指定角色当前活跃召回依赖的最早记忆目录快照版本。

由 `SQLiteRecallStore.read_earliest_pinned_version()` 调用，通过回调注入
`MemorySnapshotService.cleanup_snapshot_history()`，避免 Memory 跨模块查表。
返回 `None` 表示无活跃引用；返回 `0` 表示有召回正在初始化尚未固定版本，本轮暂停清理；
返回正整数表示活跃召回依赖的最早快照版本。
"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.progress import RecallRunStatus
from .orm_models import TurnRecallProgressRow


class EarliestPinnedVersionReading:
    """单次只读查询角色所有运行中召回的最早快照版本锚点。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次只读查询使用的异步会话。

        Args:
            session: 由仓储管理的只读异步会话。
        """
        self._session = session

    async def run(self, character_id: str) -> int | None:
        """读取角色当前所有 `running` 召回记录的最小 `snapshot_version`。

        若存在任意一条 `snapshot_version IS NULL` 的运行中记录，说明有召回正处于
        读取当前版本与落库固定之间的初始化窗口，此时通过 `COALESCE(snapshot_version, 0)`
        保守返回 `0`，通知 Memory 本轮跳过清理以防误删。

        Args:
            character_id: 所属角色标识。

        Returns:
            无活跃召回时返回 None；存在未固定版本或空库召回时返回 0；
            否则返回最小已固定快照版本号。
        """
        row = TurnRecallProgressRow
        min_version = (await self._session.execute(
            select(func.min(func.coalesce(row.snapshot_version, 0))).where(
                row.character_id == character_id,
                row.run_status == RecallRunStatus.RUNNING.value,
            )
        )).scalar_one_or_none()
        return None if min_version is None else int(min_version)
