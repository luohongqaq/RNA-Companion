"""在当前召回协程被取消时标记进度为已取消，立即释放快照版本引用。

由 `SQLiteRecallStore.cancel_recall_progress()` 调用。
当回复任务因用户取消或新消息到来而取消当前召回协程时，执行器在取消清理阶段调用本脚本，
避免已取消的召回继续占用旧快照版本。若进程硬中断未走到此处，则由后台超时回收脚本兜底。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from ..domain.progress import RecallRunStatus
from .orm_models import TurnRecallProgressRow


class RunningRecallCancellation:
    """按召回标识与执行代次将正在运行的召回标记为已取消。"""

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
        reason: str = "cancelled",
        now: datetime,
    ) -> bool:
        """条件取消当前执行代次持有的运行中召回记录。

        Args:
            recall_id: 目标召回标识。
            execution_epoch: 当前执行者持有的执行代次。
            reason: 记录在 `error_type` 中的取消原因标记。
            now: 当前 UTC 时间。

        Returns:
            成功由 `running` 转为 `cancelled` 时返回 True；已结束或代次不匹配时返回 False。
        """
        utc_now = BackendTime.utc(now)
        row = TurnRecallProgressRow
        result = await self._session.execute(
            update(row)
            .where(
                row.recall_id == recall_id,
                row.execution_epoch == execution_epoch,
                row.run_status == RecallRunStatus.RUNNING.value,
            )
            .values(
                run_status=RecallRunStatus.CANCELLED.value,
                error_type=reason,
                updated_at=utc_now,
                completed_at=utc_now,
            )
        )
        return int(result.rowcount or 0) > 0
