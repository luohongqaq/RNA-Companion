"""领取或恢复指定对话回合的在线召回进度。

由 `SQLiteRecallStore.claim_or_resume_progress()` 在单个写事务中调用。
首次执行时创建 `running` 主行且 `snapshot_version=None`（立即触发快照保护），
崩溃重领或换手时校验并推进 `execution_epoch`，保留原有 `snapshot_version`、
`search_deadline_at` 与各并发分支已落库的进度和步骤；已完成记录直接只读返回。
正常停机时快照已释放，同一任务重新领取后使用新快照和新的搜索期限。
"""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.recall import RecallRequest
from shared.jobs import JOB_RUNNER_STOPPED
from shared.time import BackendTime

from ..domain.execution import RecallStep
from ..domain.progress import (
    RecallBranch,
    RecallBranchProgress,
    RecallOwnershipLostError,
    RecallRunStatus,
    RecallStage,
    TurnRecallProgress,
)
from .orm_models import RecallBranchProgressRow, RecallStepRow, TurnRecallProgressRow


class TurnRecallProgressClaiming:
    """在单次事务内创建或认领恢复某回合输入版本的召回进度。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次写事务使用的异步会话。

        Args:
            session: 由仓储管理的异步写会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        request: RecallRequest,
        *,
        search_deadline_at: datetime,
        now: datetime,
    ) -> TurnRecallProgress:
        """创建新召回或接管恢复已有召回进度。

        Args:
            character_id: 所属角色标识。
            request: Conversation 传入的回合、输入版本及任务认领信息。
            search_deadline_at: 首次召回和停机后重新召回的期限，接管运行中进度时沿用原期限。
            now: 当前 UTC 时间。

        Returns:
            包含最新 `execution_epoch` 与各分支已落库进度和步骤的 `TurnRecallProgress`。

        Raises:
            RecallOwnershipLostError: 同一任务的旧 `retry_count` 试图倒退接管，
                或已取消的记录不符合停机后重领条件。
        """
        progress_row = (await self._session.execute(
            select(TurnRecallProgressRow).where(
                TurnRecallProgressRow.character_id == character_id,
                TurnRecallProgressRow.conversation_id == request.conversation_id,
                TurnRecallProgressRow.turn_id == request.turn_id,
                TurnRecallProgressRow.input_version == request.input_version,
            )
        )).scalar_one_or_none()

        utc_now = BackendTime.utc(now)

        # 停机已释放旧快照，不能将旧分支的编号和工具结果拼到新快照上。
        # 只有原任务的新领取代次能在同一事务中替换这次未完成的召回。
        if (
            progress_row is not None
            and progress_row.run_status == RecallRunStatus.CANCELLED.value
            and progress_row.error_type == JOB_RUNNER_STOPPED
            and progress_row.job_id == request.job_id
            and request.retry_count > progress_row.retry_count
        ):
            await self._session.delete(progress_row)
            await self._session.flush()
            progress_row = None

        # 1. 首次进入本回合该输入版本：建新主行，snapshot_version 先留空以保护初始化窗口。
        if progress_row is None:
            progress_row = TurnRecallProgressRow(
                recall_id=str(uuid4()),
                character_id=character_id,
                conversation_id=request.conversation_id,
                turn_id=request.turn_id,
                input_version=request.input_version,
                job_id=request.job_id,
                retry_count=request.retry_count,
                execution_epoch=1,
                run_status=RecallRunStatus.RUNNING.value,
                stage=RecallStage.INITIALIZING.value,
                snapshot_version=None,
                search_deadline_at=BackendTime.utc(search_deadline_at),
                result_status=None,
                reason=None,
                summary_text=None,
                error_type=None,
                error_message=None,
                created_at=utc_now,
                updated_at=utc_now,
                completed_at=None,
            )
            self._session.add(progress_row)
            await self._session.flush()
            return progress_row.to_domain(branch_progresses=())

        # 2. 已完成的记录直接返回已有结果，不重复推进代次。
        if progress_row.run_status == RecallRunStatus.COMPLETED.value:
            branch_progresses = await self._load_branch_progresses(progress_row.recall_id)
            return progress_row.to_domain(branch_progresses=branch_progresses)

        # 3. 已取消的旧输入版本不允许重新激活。
        if progress_row.run_status == RecallRunStatus.CANCELLED.value:
            raise RecallOwnershipLostError(
                "该回合输入版本的召回记录已取消，不能恢复执行。",
                recall_id=progress_row.recall_id,
            )

        # 4. 运行中恢复换手：同任务拒绝更小的 retry_count 倒退接管，合法换手推进 execution_epoch。
        if progress_row.job_id == request.job_id and request.retry_count < progress_row.retry_count:
            raise RecallOwnershipLostError(
                "旧的重试代次不能接管更新的召回执行。",
                recall_id=progress_row.recall_id,
            )

        progress_row.job_id = request.job_id
        progress_row.retry_count = request.retry_count
        progress_row.execution_epoch += 1
        progress_row.updated_at = utc_now
        await self._session.flush()

        branch_progresses = await self._load_branch_progresses(progress_row.recall_id)
        return progress_row.to_domain(branch_progresses=branch_progresses)

    async def _load_branch_progresses(self, recall_id: str) -> tuple[RecallBranchProgress, ...]:
        """按分支加载本召回所有已落库的独立进度，并将各自步骤装配进对应信封。"""
        branch_rows = (await self._session.execute(
            select(RecallBranchProgressRow)
            .where(RecallBranchProgressRow.recall_id == recall_id)
            .order_by(RecallBranchProgressRow.branch.asc())
        )).scalars().all()

        step_rows = (await self._session.execute(
            select(RecallStepRow)
            .where(RecallStepRow.recall_id == recall_id)
            .order_by(RecallStepRow.branch.asc(), RecallStepRow.step_index.asc())
        )).scalars().all()

        steps_by_branch: dict[RecallBranch, list[RecallStep]] = {}
        for step_row in step_rows:
            branch = RecallBranch(step_row.branch)
            steps_by_branch.setdefault(branch, []).append(step_row.to_domain())

        loaded: list[RecallBranchProgress] = []
        seen_branches: set[RecallBranch] = set()
        for branch_row in branch_rows:
            branch = RecallBranch(branch_row.branch)
            seen_branches.add(branch)
            loaded.append(
                branch_row.to_domain(steps=tuple(steps_by_branch.get(branch, ()))),
            )

        # 兜底：若某分支已写入步骤但尚未创建分支进度行，也保留其已落库步骤供崩溃恢复。
        for branch, branch_steps in steps_by_branch.items():
            if branch not in seen_branches:
                loaded.append(
                    RecallBranchProgress(
                        branch=branch,
                        stage=RecallStage.EXPLORING,
                        steps=tuple(branch_steps),
                    )
                )

        return tuple(loaded)
