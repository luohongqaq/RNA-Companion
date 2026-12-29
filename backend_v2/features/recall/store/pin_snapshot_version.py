"""在执行代次校验下为运行中的召回固定角色目录快照版本。

由 `SQLiteRecallStore.pin_snapshot_version()` 在单个写事务中调用。
仅允许将 `snapshot_version` 从 `NULL` 写入一次（重复写入相同版本幂等通过），
确保同一次召回全过程始终锚定同一份记忆快照。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from ..domain.progress import RecallOwnershipLostError, RecallRunStatus, RecallStage
from .orm_models import TurnRecallProgressRow


class SnapshotVersionPinning:
    """原子固定本回合召回使用的角色目录版本号。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次写事务使用的异步会话。

        Args:
            session: 由仓储管理的异步写会话。
        """
        self._session = session

    async def run(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        snapshot_version: int,
        now: datetime,
    ) -> None:
        """条件写入本轮固定的快照版本，并推进阶段至 `preflight`。

        Args:
            recall_id: 召回标识。
            execution_epoch: 当前执行者持有的执行代次。
            snapshot_version: 从 Memory 取得的角色当前目录版本（0 表示空库）。
            now: 当前 UTC 时间。

        Raises:
            ValueError: `snapshot_version` 为负数。
            RecallOwnershipLostError: 执行代次过期、记录非运行态，或试图覆盖已固定的不同版本。
        """
        if type(snapshot_version) is not int or snapshot_version < 0:
            raise ValueError("快照版本号必须为非负整数。")

        row = TurnRecallProgressRow
        utc_now = BackendTime.utc(now)

        # 仅在持有当前代次、处于运行态且尚未固定版本（或写入相同版本）时更新。
        result = await self._session.execute(
            update(row)
            .where(
                row.recall_id == recall_id,
                row.execution_epoch == execution_epoch,
                row.run_status == RecallRunStatus.RUNNING.value,
                (row.snapshot_version.is_(None)) | (row.snapshot_version == snapshot_version),
            )
            .values(
                snapshot_version=snapshot_version,
                stage=RecallStage.PREFLIGHT.value,
                updated_at=utc_now,
            )
        )
        if int(result.rowcount or 0) == 0:
            raise RecallOwnershipLostError("固定快照版本失败：执行代次已失权或快照版本已被固定为其他值。")
