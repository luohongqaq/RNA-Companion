"""在执行代次校验下保存或更新单条并发选材分支的独立进度。

由 `SQLiteRecallStore.save_branch_progress()` 在单个写事务中调用，也被
`RecallStepSaving` 在同事务内复用。先核对主表 `turn_recall_progress` 仍由当前执行代次
持有且处于运行态，再按主键 `(recall_id, branch)` 写入或更新 `recall_branch_progress` 行。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from ..domain.progress import (
    RecallBranchProgress,
    RecallOwnershipLostError,
    RecallRunStatus,
)
from .orm_models import RecallBranchProgressRow, TurnRecallProgressRow


class RecallBranchProgressSaving:
    """在主表执行代次校验保护下持久化单条选材分支的进度与降级状态。"""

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
        branch_progress: RecallBranchProgress,
        now: datetime,
    ) -> None:
        """校验主表执行代次并写入或更新指定分支的进度行。

        Args:
            recall_id: 所属召回标识。
            execution_epoch: 当前执行者持有的执行代次。
            branch_progress: 待落库的单分支进度信封。
            now: 当前 UTC 时间。

        Raises:
            RecallOwnershipLostError: 主表执行代次已失权或召回已结束。
        """
        utc_now = BackendTime.utc(now)
        parent = TurnRecallProgressRow
        result = await self._session.execute(
            update(parent)
            .where(
                parent.recall_id == recall_id,
                parent.execution_epoch == execution_epoch,
                parent.run_status == RecallRunStatus.RUNNING.value,
            )
            .values(updated_at=utc_now)
        )
        if int(result.rowcount or 0) == 0:
            raise RecallOwnershipLostError("保存分支召回进度失败：执行代次已失权或召回已结束。")

        await self.upsert_branch_row(recall_id, branch_progress=branch_progress, utc_now=utc_now)
        await self._session.flush()

    async def upsert_branch_row(
        self,
        recall_id: str,
        *,
        branch_progress: RecallBranchProgress,
        utc_now: datetime,
    ) -> None:
        """在已通过主表执行代次校验的事务内写入或覆盖单条分支进度行。"""
        existing = await self._session.get(
            RecallBranchProgressRow, (recall_id, branch_progress.branch.value),
        )
        progress_json = dict(branch_progress.progress_payload)
        degraded_flag = 1 if branch_progress.degraded else 0

        if existing is None:
            self._session.add(RecallBranchProgressRow(
                recall_id=recall_id,
                branch=branch_progress.branch.value,
                stage=branch_progress.stage.value,
                progress_json=progress_json,
                degraded=degraded_flag,
                error_type=branch_progress.error_type,
                error_message=branch_progress.error_message,
                updated_at=utc_now,
            ))
        else:
            existing.stage = branch_progress.stage.value
            existing.progress_json = progress_json
            existing.degraded = degraded_flag
            existing.error_type = branch_progress.error_type
            existing.error_message = branch_progress.error_message
            existing.updated_at = utc_now
