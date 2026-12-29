"""把租约过期的任务收回待领。

运行期间，仓储只重置租约截止时间已到的运行中任务，保留仍在有效期内的领取。
重置后由调度器重新扫描和领取。启动时的全量收回由 reclaim_reply_jobs 处理。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, Phase

from ...domain.reply_job import REPLY_TRANSITIONS
from ..orm_models import ReplyJobRow


class ReplyJobResetting:
    """把执行者已经消失的任务放回待领。

    进程崩溃或被取消时，任务会停在 running 且没人再管它。租约到期说明
    那个执行者不会再回来了，这里把它收回。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于重置已中断的回复任务。"""
        self._session = session

    async def run(self, now: datetime) -> int:
        """收回租约过期的任务。

        Args:
            now: 当前时间。

        Returns:
            收回了多少条。
        """
        result = await self._session.execute(
            update(ReplyJobRow)
            .where(
                ReplyJobRow.state == Phase.RUNNING,
                ReplyJobRow.lease_until.is_not(None),
                # 带等号：和领取处「租约还有效」的判断（> now）正好互补，到期那一刻算过期。
                ReplyJobRow.lease_until <= now,
            )
            .values(
                state=REPLY_TRANSITIONS.next_phase(
                    Phase.RUNNING, JobEvent.EXPIRED,
                ).value,
                lease_until=None,
                updated_at=now,
            )
        )
        return result.rowcount
