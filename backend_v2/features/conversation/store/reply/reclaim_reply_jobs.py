"""在启动派发器前收回上次进程遗留的运行中任务。

启动派发器时，应用已经持有数据目录独占锁，库中的运行中任务均来自上个进程，
无需等待租约过期。正常运行期间只由 reset_reply_jobs 回收过期任务。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, Phase

from ...domain.reply_job import REPLY_TRANSITIONS
from ..orm_models import ReplyJobRow


class ReplyJobReclaiming:
    """把执行中的任务全部放回待领。

    只允许在"确定没有其他执行者"时调用：进程刚拿到数据目录独占锁、派发器
    还没启动的那一刻。锁证明上一个进程已经死了，所以这些任务不会有人再来
    完成它们。多进程共享一个库时禁止调用。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于回收执行中的回复任务。"""
        self._session = session

    async def run(self, now: datetime) -> int:
        """收回全部执行中的任务。

        Args:
            now: 当前时间。

        Returns:
            收回了多少条。
        """
        result = await self._session.execute(
            update(ReplyJobRow)
            .where(ReplyJobRow.state == Phase.RUNNING)
            .values(
                state=REPLY_TRANSITIONS.next_phase(
                    Phase.RUNNING, JobEvent.EXPIRED,
                ).value,
                lease_until=None,
                updated_at=now,
            )
        )
        return result.rowcount
