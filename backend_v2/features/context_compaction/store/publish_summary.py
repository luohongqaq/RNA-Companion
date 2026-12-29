"""把生成好的摘要写成快照。

执行器通过仓储提交生成结果。脚本核对领取代次，在同一事务中写入摘要快照
并完成任务，由仓储统一提交。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, Phase

from ..domain.job import next_state
from .orm_models import CompactionJobRow, ContextSnapshotRow


class SummaryPublishing:
    """写快照并把任务收尾，两步在同一笔事务里。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于提交摘要和任务终态。"""
        self._session = session

    async def run(
        self,
        job_id: str,
        retry_count: int,
        summary_text: str,
        summary_json: dict,
        content_hash: str,
        now: datetime,
    ) -> bool:
        """发布一份摘要。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的代次。
            summary_text: 渲染后的摘要文本。
            summary_json: 结构化摘要，供下一份摘要继承。
            content_hash: 摘要文本的哈希。
            now: 生成时间。

        Returns:
            是否写下（或已经存在）；任务已经被别人接手时返回 False。
        """

        job = await self._session.scalar(
            select(CompactionJobRow).where(CompactionJobRow.job_id == job_id)
        )
        if job is None or job.state != Phase.RUNNING or job.retry_count != retry_count:
            return False

        existing = await self._session.scalar(
            select(ContextSnapshotRow.snapshot_id).where(
                ContextSnapshotRow.window_id == job.window_id,
                ContextSnapshotRow.through_turn_seq == job.frozen_through_turn_seq,
            )
        )
        if existing is None:
            self._session.add(
                ContextSnapshotRow.record(
                    window_id=job.window_id,
                    job_id=job.job_id,
                    summary_text=summary_text,
                    summary_json=summary_json,
                    from_turn_seq=1,
                    through_turn_seq=job.frozen_through_turn_seq,
                    content_hash=content_hash,
                    now=now,
                )
            )
            await self._session.flush()
        job.state = next_state(job.state, JobEvent.DONE)
        job.lease_until = None
        job.finished_at = now
        job.updated_at = now
        return True
