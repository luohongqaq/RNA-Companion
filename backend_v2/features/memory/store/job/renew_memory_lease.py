"""给正在执行的任务续租。

执行器在模型调用期间按心跳调用，租约到期时间随之前移；失去租约（被回收或
被别人领取）时返回 False，执行器应尽快停下。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import Lease, Phase

from ..orm_models import MemoryJobRow


class MemoryLeaseRenewal:
    """刷新手头任务的租约。

    Args:
        session: 已开启的写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入核对领取代次并续租的事务。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def run(
        self, job_id: str, attempt: int, now: datetime, lease: Lease,
    ) -> bool:
        """续租一次。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。
            now: 续租时间。
            lease: 这次领取的租约参数。

        Returns:
            还在这次领取名下时为 True。
        """

        # 把领取代次放进更新条件，避免旧执行器的心跳延长接手者的租约。
        result = await self._session.execute(
            update(MemoryJobRow)
            .where(
                MemoryJobRow.job_id == job_id,
                MemoryJobRow.state == Phase.RUNNING,
                MemoryJobRow.attempt == attempt,
            )
            .values(lease_until=lease.deadline(now), updated_at=now)
        )
        return result.rowcount > 0
