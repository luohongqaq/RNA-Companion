"""读一个窗口的摘要状态：能带走哪一段、摘要写好了没有。

压缩仓储在读会话中先查已发布快照，再查最新冻结点与失败状态。
手动封存的失败按请求单独核对，避免旧快照掩盖整窗摘要失败。
交接服务按自动换窗或手动封存的要求使用返回的边界。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.context_compaction import CompactionState
from shared.jobs import Phase
from .orm_models import CompactionJobRow, ContextSnapshotRow


class CompactionStateReading:
    """读压缩侧交给交接事务的两个条件。

    对话模块只拿这两个值做判断，不认识任务和快照长什么样。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于核对窗口压缩状态。"""
        self._session = session

    async def manual_failed(self, window_id: str, through_turn_seq: int, request_id: str) -> bool:
        """核对本次封存请求的摘要任务是否已终态失败。"""
        job = CompactionJobRow
        failed = await self._session.scalar(
            select(job.job_id).where(
                job.window_id == window_id,
                job.frozen_through_turn_seq == through_turn_seq,
                job.seal_request_id == request_id,
                job.state == Phase.FAILED,
            )
        )
        return failed is not None

    async def run(self, window_id: str) -> CompactionState:
        """读窗口的摘要状态。

        Args:
            window_id: 窗口标识。

        Returns:
            能带走哪一段的终点，以及 ready / pending / failed。
            摘要就绪时取它的覆盖终点；还在生成或已终态失败时取任务的冻结点——
            那之前的一段先不带走，等摘要写出来再由后继按前驱摘要补上。
        """

        covered = await self._session.scalar(
            select(ContextSnapshotRow.through_turn_seq)
            .where(
                ContextSnapshotRow.window_id == window_id,
                ContextSnapshotRow.state == "ready",
            )
            .order_by(ContextSnapshotRow.through_turn_seq.desc())
            .limit(1)
        )
        if covered is not None:
            return CompactionState(int(covered), "ready")
        frozen = await self._session.scalar(
            select(CompactionJobRow.frozen_through_turn_seq)
            .where(
                CompactionJobRow.window_id == window_id,
                # 已取消的封存不会再产生摘要，不能据此截掉原文。
                CompactionJobRow.state != Phase.OBSOLETE,
            )
            .order_by(CompactionJobRow.frozen_through_turn_seq.desc())
            .limit(1)
        )
        if frozen is None:
            return CompactionState(None, "pending")
        failed = await self._session.scalar(
            select(CompactionJobRow.job_id)
            .where(
                CompactionJobRow.window_id == window_id,
                CompactionJobRow.state == Phase.FAILED.value,
            )
            .limit(1)
        )
        return CompactionState(int(frozen), "failed" if failed is not None else "pending")
