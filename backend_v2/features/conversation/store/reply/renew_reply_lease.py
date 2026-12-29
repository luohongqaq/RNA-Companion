"""给一条正在执行的任务续租。

执行器在耗时步骤期间通过仓储延长租约。脚本核对运行状态和领取代次，
更新未命中时返回失败，让旧执行者停止推进已被接管或作废的任务。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import Phase
from ..orm_models import ReplyJobRow


class ReplyJobLeaseRenewal:
    """把租约往后推，并确认这条任务还在自己手里。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于续签回复任务租约。"""
        self._session = session

    async def run(
        self, job_id: str, retry_count: int, now: datetime, lease_until: datetime,
    ) -> bool:
        """续租一次。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的领取代次。
            now: 当前时间。
            lease_until: 新的租约到期时间。

        Returns:
            是否续成功；任务已被别人接管时返回 False。
        """
        # 代次一起比对：租约过期后任务可能已经被别人领走，
        # 那时 retry_count 已经前进，这个执行者必须停下来。
        result = await self._session.execute(
            update(ReplyJobRow)
            .where(
                ReplyJobRow.job_id == job_id,
                ReplyJobRow.state == Phase.RUNNING,
                ReplyJobRow.retry_count == retry_count,
            )
            .values(lease_until=lease_until, updated_at=now)
        )
        return result.rowcount > 0
