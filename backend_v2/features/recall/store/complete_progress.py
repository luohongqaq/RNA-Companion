"""在执行代次校验下完成单回合召回并固化最终结果，同时释放快照版本引用。

由 `SQLiteRecallStore.complete_recall_progress()` 在单个写事务中调用。
一旦写入 `completed`，`read_earliest_pinned_version()` 不再受该行约束，
且后续重复恢复直接返回此处固化的 `RecallResult`。
"""

from datetime import datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.recall import RecallResult, RecallStatus
from shared.time import BackendTime

from ..domain.progress import RecallOwnershipLostError, RecallRunStatus
from ..domain.selection import RecallReason
from .orm_models import TurnRecallProgressRow


class TurnRecallProgressCompletion:
    """按执行代次条件将运行中的召回标记为已完成并保存交付结果。"""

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
        result_status: RecallStatus,
        reason: RecallReason,
        summary_text: str = "",
        error_type: str | None = None,
        error_message: str | None = None,
        now: datetime,
    ) -> RecallResult:
        """原子写入最终状态与总结正文，返回交付给回复侧的 `RecallResult`。

        完成时保留召回结束时所在的业务阶段 `stage`，便于排障识别结束点。

        Args:
            recall_id: 召回标识。
            execution_epoch: 当前执行者持有的执行代次。
            result_status: 交付给回复侧的结果态（`ready` / `empty` / `incomplete`）。
            reason: 召回结束原因。
            summary_text: 最终总结文本，仅 `ready` 时非空。
            error_type: 未完成或降级时的内部错误类型。
            error_message: 未完成或降级时的内部错误说明。
            now: 当前 UTC 时间。

        Returns:
            校验过的 `RecallResult`。

        Raises:
            ValueError: `result_status` 与 `summary_text` 组合违反 `RecallResult` 约束。
            RecallOwnershipLostError: 执行代次已过期或召回已结束。
        """
        recall_result = RecallResult(
            recall_id=recall_id,
            status=result_status,
            summary=summary_text,
        )

        utc_now = BackendTime.utc(now)
        values: dict[str, Any] = {
            "run_status": RecallRunStatus.COMPLETED.value,
            "result_status": result_status.value,
            "reason": reason.value,
            "summary_text": summary_text or None,
            "error_type": error_type,
            "error_message": error_message,
            "updated_at": utc_now,
            "completed_at": utc_now,
        }

        row = TurnRecallProgressRow
        result = await self._session.execute(
            update(row)
            .where(
                row.recall_id == recall_id,
                row.execution_epoch == execution_epoch,
                row.run_status == RecallRunStatus.RUNNING.value,
            )
            .values(**values)
        )
        if int(result.rowcount or 0) == 0:
            raise RecallOwnershipLostError("完成召回失败：执行代次已失权或召回已结束。")
        return recall_result
