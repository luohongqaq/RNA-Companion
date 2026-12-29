"""领取一条摘要任务。

后台执行器通过仓储领取任务。脚本在当前会话中更新领取状态并返回冻结点和领取代次，
由仓储提交后再开始生成摘要。
"""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, Phase

from ..domain.job import ClaimedCompactionJob, next_state
from .orm_models import CompactionJobRow


class CompactionJobClaiming:
    """把一条待领任务改成执行中。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于领取摘要任务。"""
        self._session = session

    async def run(
        self, job_id: str, now: datetime, lease_until: datetime,
    ) -> ClaimedCompactionJob | None:
        """领取一条任务。

        Args:
            job_id: 任务标识。
            now: 领取时间。
            lease_until: 这次领取的租约到期时间。

        Returns:
            领取成功时返回执行需要的数据；领不到时返回 None。
        """

        found = (
            await self._session.execute(
                select(
                    CompactionJobRow.window_id,
                    CompactionJobRow.seal_request_id,
                    CompactionJobRow.frozen_through_turn_seq,
                    CompactionJobRow.retry_count,
                )
                .where(CompactionJobRow.job_id == job_id)
            )
        ).one_or_none()
        if found is None:
            return None

        result = await self._session.execute(
            update(CompactionJobRow)
            .where(
                CompactionJobRow.job_id == job_id,
                CompactionJobRow.state == Phase.READY,
                CompactionJobRow.retry_count == found.retry_count,
                CompactionJobRow.seal_request_id == found.seal_request_id,
                CompactionJobRow.available_at <= now,
            )
            .values(
                state=next_state(Phase.READY, JobEvent.CLAIMED),
                lease_until=lease_until,
                retry_count=CompactionJobRow.retry_count + 1,
                updated_at=now,
            )
        )
        if result.rowcount == 0:
            return None

        return ClaimedCompactionJob(
            job_id=job_id,
            window_id=found.window_id,
            seal_request_id=found.seal_request_id,
            through_turn_seq=found.frozen_through_turn_seq,
            retry_count=found.retry_count + 1,
        )
