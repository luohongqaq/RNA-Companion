"""在执行代次校验下写入或更新召回分支的单一步骤，并可选同事务更新该分支进度。

由 `SQLiteRecallStore.save_recall_step()` 在单个写事务中调用。
先对主表 `turn_recall_progress` 做执行代次条件更新，再写入或覆盖对应
`(recall_id, branch, step_index)` 的 `recall_steps` 行；当同时传入 `branch_progress` 时，
在同一事务中原子更新 `recall_branch_progress`（如最新编号表与短游标表）。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from ..domain.execution import RecallStep
from ..domain.progress import (
    RecallBranch,
    RecallBranchProgress,
    RecallOwnershipLostError,
    RecallRunStatus,
)
from .orm_models import RecallStepRow, TurnRecallProgressRow
from .save_branch_progress import RecallBranchProgressSaving


class RecallStepSaving:
    """在主表代次校验保护下持久化单步模型输出、工具轻量结果与可选分支进度。"""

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
        branch: RecallBranch,
        step: RecallStep,
        now: datetime,
        branch_progress: RecallBranchProgress | None = None,
    ) -> None:
        """校验主表执行代次并原子写入指定分支的步骤行及可选分支进度行。

        Args:
            recall_id: 所属召回标识。
            execution_epoch: 当前执行者持有的执行代次。
            branch: 步骤归属的召回分支。
            step: 本步的模型输出、工具参数及已完成的工具轻量结果记录。
            now: 当前 UTC 时间。
            branch_progress: 可选同事务同步更新的该分支进度信封。

        Raises:
            ValueError: 传入的 `branch_progress` 分支标识与 `branch` 不一致。
            RecallOwnershipLostError: 主表执行代次已过期或召回已结束。
        """
        if branch_progress is not None and branch_progress.branch is not branch:
            raise ValueError(
                f"步骤分支 ({branch.value}) 与同步保存的分支进度 ({branch_progress.branch.value}) 不一致。",
            )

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
            raise RecallOwnershipLostError("保存召回步骤失败：执行代次已失权或召回已结束。")

        existing = await self._session.get(RecallStepRow, (recall_id, branch.value, step.step_index))
        if existing is None:
            self._session.add(RecallStepRow.from_domain(recall_id, step, utc_now, branch=branch))
        else:
            existing.apply_domain(step)

        if branch_progress is not None:
            await RecallBranchProgressSaving(self._session).upsert_branch_row(
                recall_id,
                branch_progress=branch_progress,
                utc_now=utc_now,
            )

        await self._session.flush()
