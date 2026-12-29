"""给一个窗口登记摘要任务。

压缩服务通过仓储登记冻结范围。自动摘要复用同一窗口的任务，手动封存可抢占
尚未完成的任务。仓储提交后由后台执行器领取。
"""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, LIVE_JOB_STATES, Phase

from ..domain.job import next_state
from .orm_models import CompactionJobRow


class CompactionJobRegistration:
    """登记一条摘要任务；同一窗口只有一份自动摘要。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于登记窗口摘要任务。"""
        self._session = session

    async def run(
        self, window_id: str, through_turn_seq: int, now: datetime, *, seal_request_id: str | None = None,
    ) -> str | None:
        """登记一条任务。

        Args:
            window_id: 所属窗口。
            through_turn_seq: 冻结点，第 1 到这一轮进摘要。
            now: 登记时间。
            seal_request_id: 手动封存请求标识。传入时先作废这个窗口上还没跑完的自动任务，再登记整窗的；
                同一冻结点已经有旧任务时把它放回待领，不另建一条。

        Returns:
            新建或重开的任务标识，无需登记时返回 None。
        """

        if seal_request_id is not None:
            await self._preempt(window_id, now)
        else:
            # 取消封存留下的作废记录不占自动摘要名额，终态失败仍遵守重试上限。
            existing = await self._session.scalar(
                select(CompactionJobRow.job_id).where(
                    CompactionJobRow.window_id == window_id,
                    CompactionJobRow.state != Phase.OBSOLETE,
                ).limit(1)
            )
            if existing is not None:
                return None
        return await self._create_or_reopen(window_id, through_turn_seq, now, seal_request_id)

    async def resume(self, window_id: str, through_turn_seq: int, request_id: str) -> bool:
        """启动时找回匹配的未完成摘要任务，为旧任务补齐封存请求标识。

        Args:
            window_id: 待封存窗口。
            through_turn_seq: 封存要求的冻结点。
            request_id: 待恢复的封存请求标识。

        Returns:
            是否找到可继续等待的摘要任务。
        """
        job = await self._session.scalar(
            select(CompactionJobRow).where(
                CompactionJobRow.window_id == window_id,
                CompactionJobRow.frozen_through_turn_seq == through_turn_seq,
                CompactionJobRow.state.in_(LIVE_JOB_STATES),
            )
        )
        if job is None or job.seal_request_id not in (None, request_id):
            return False
        # 升级前的任务没有请求标识。恢复时保留退避时间与失败次数。
        job.seal_request_id = request_id
        return True

    async def _preempt(self, window_id: str, now: datetime) -> None:
        """手动封存前作废窗口中尚未完成的任务。"""

        await self._session.execute(
            update(CompactionJobRow)
            .where(
                CompactionJobRow.window_id == window_id,
                CompactionJobRow.state.in_(LIVE_JOB_STATES),
            )
            .values(
                state=next_state(Phase.RUNNING, JobEvent.SUPERSEDED),
                lease_until=None,
                finished_at=now,
                updated_at=now,
            )
        )

    async def _create_or_reopen(
        self, window_id: str, through_turn_seq: int, now: datetime, seal_request_id: str | None,
    ) -> str | None:
        """按窗口和冻结点复用唯一记录，保留领取代次以拒绝旧执行器回写。

        Args:
            window_id: 所属窗口。
            through_turn_seq: 摘要覆盖的最后一轮。
            now: 登记时间。
            seal_request_id: 手动封存请求标识，自动登记时清空旧标识。

        Returns:
            任务标识，同一冻结点已经完成时返回 None。
        """
        existing = await self._session.scalar(
            select(CompactionJobRow).where(
                CompactionJobRow.window_id == window_id,
                CompactionJobRow.frozen_through_turn_seq == through_turn_seq,
            )
        )
        if existing is not None:
            if existing.state == Phase.DONE:
                return None
            existing.state = next_state(existing.state, JobEvent.REOPENED)
            existing.available_at = now
            existing.lease_until = None
            existing.seal_request_id = seal_request_id
            existing.failure_count = 0
            existing.failure_json = None
            existing.finished_at = None
            existing.updated_at = now
            await self._session.flush()
            return existing.job_id

        row = CompactionJobRow.schedule(window_id, through_turn_seq, now)
        row.seal_request_id = seal_request_id
        self._session.add(row)
        await self._session.flush()
        return row.job_id
