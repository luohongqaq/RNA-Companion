"""把没跑完的摘要任务收回待领。

仓储在恢复任务时调用本脚本，将未完成的执行记录重置为可领取状态。
仓储负责提交事务，后台执行器负责重新领取。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, LIVE_JOB_STATES, Phase

from ..domain.job import next_state
from .orm_models import CompactionJobRow


class CompactionJobResetting:
    """把没有执行者的任务放回待领。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于恢复中断的摘要任务。"""
        self._session = session

    async def run(self, now: datetime) -> int:
        """收回租约过期的任务。

        Args:
            now: 当前时间。

        Returns:
            收回了多少条。
        """

        result = await self._session.execute(
            update(CompactionJobRow)
            .where(
                CompactionJobRow.state == Phase.RUNNING,
                CompactionJobRow.lease_until.is_not(None),
                # 带等号：和领取处「租约还有效」的判断正好互补，到期那一刻算过期。
                CompactionJobRow.lease_until <= now,
            )
            .values(
                state=next_state(Phase.RUNNING, JobEvent.EXPIRED),
                lease_until=None,
                updated_at=now,
            )
        )
        return result.rowcount

    async def obsolete_live(self, window_id: str, seal_request_id: str, now: datetime) -> int:
        """作废一个窗口上还没跑完的任务。

        手动封存被取消时用：摘要不再需要，任务也不该再写回快照。

        Args:
            window_id: 窗口标识。
            seal_request_id: 只作废该封存请求的任务。
            now: 作废时间。

        Returns:
            作废了几条。
        """

        result = await self._session.execute(
            update(CompactionJobRow)
            .where(
                CompactionJobRow.window_id == window_id,
                CompactionJobRow.seal_request_id == seal_request_id,
                CompactionJobRow.state.in_(LIVE_JOB_STATES),
            )
            .values(
                state=next_state(Phase.RUNNING, JobEvent.SUPERSEDED),
                lease_until=None,
                finished_at=now,
                updated_at=now,
            )
        )
        return result.rowcount

    async def interrupted(self, now: datetime) -> int:
        """收回上次进程停下时还在执行的任务，保留之前累计的失败次数。

        等待退避的任务保留原来的可领取时间：它们的执行者不是这次启动弄丢的。

        Args:
            now: 当前时间。

        Returns:
            收回了多少条。
        """

        result = await self._session.execute(
            update(CompactionJobRow)
            .where(CompactionJobRow.state == Phase.RUNNING)
            .values(
                state=next_state(Phase.RUNNING, JobEvent.EXPIRED),
                available_at=now,
                lease_until=None,
                updated_at=now,
            )
        )
        return result.rowcount
