"""回收超过搜索截止时间加宽限期仍滞留运行态的崩溃孤儿召回记录。

由 `SQLiteRecallStore.reclaim_expired_running_recalls()` 调用，供后台定期维护任务在
清理记忆快照历史前先行执行，防止异常崩溃遗留的僵死 `running` 行永久锁住旧快照版本。
"""

from datetime import datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from ..domain.progress import RecallRunStatus
from .orm_models import TurnRecallProgressRow


class ExpiredRunningRecallReclamation:
    """批量将超期滞留的运行中召回转为已取消，释放快照版本引用。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次写事务使用的异步会话。

        Args:
            session: 由仓储管理的异步写会话。
        """
        self._session = session

    async def run(self, *, now: datetime, grace_period: timedelta) -> int:
        """回收已超过宽限期的滞留运行中记录。

        Args:
            now: 当前 UTC 时间。
            grace_period: 搜索截止时间之后的额外宽限时长。

        Returns:
            本次由 `running` 转为 `cancelled` 的滞留记录数。
        """
        utc_now = BackendTime.utc(now)
        cutoff = utc_now - grace_period
        row = TurnRecallProgressRow
        result = await self._session.execute(
            update(row)
            .where(
                row.run_status == RecallRunStatus.RUNNING.value,
                row.search_deadline_at < cutoff,
                # 同时检查最近宽限期内没有任何阶段推进或步骤更新，防止误杀仍在正常跑总结的活跃召回。
                row.updated_at < cutoff,
            )
            .values(
                run_status=RecallRunStatus.CANCELLED.value,
                error_type="expired_orphan",
                updated_at=utc_now,
                completed_at=utc_now,
            )
        )
        return int(result.rowcount or 0)
