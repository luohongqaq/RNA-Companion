"""给正在生成的摘要任务续租。

执行器在模型调用期间按心跳续租：租约只覆盖两次心跳之间，不覆盖整次调用。
代次或状态对不上说明任务已经被别人接手，续租失败，调用方不再发布结果。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import Phase

from .orm_models import CompactionJobRow


class CompactionLeaseRenewal:
    """刷新一条运行中任务的租约。

    Args:
        session: 已开启的写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于续签摘要任务租约。"""
        self._session = session

    async def run(
        self, job_id: str, retry_count: int, now: datetime, lease_until: datetime,
    ) -> bool:
        """续一次租。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的代次。
            now: 续租时间。
            lease_until: 新的到期时间。

        Returns:
            还在这次领取名下时为 True。
        """

        result = await self._session.execute(
            update(CompactionJobRow)
            .where(
                CompactionJobRow.job_id == job_id,
                CompactionJobRow.state == Phase.RUNNING,
                CompactionJobRow.retry_count == retry_count,
            )
            .values(lease_until=lease_until, updated_at=now)
        )
        return result.rowcount > 0
