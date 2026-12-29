"""把没跑完的记忆任务收回待领。

租约到期表示执行者已经掉线；启动收回表示上次进程停下时还在跑。两者都只改
运行态、不动阶段——转移表里每个阶段对 EXPIRED 的目标都是本阶段的 ready。
启动收回保留领取代次和累计失败次数，防止重启反复刷新重试预算。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import Phase

from ..orm_models import MemoryJobRow


class MemoryJobResetter:
    """批量收回租约过期或进程中断时残留的运行中任务。

    Args:
        session: 已开启的写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入回收中断或过期任务的事务。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def expired(self, now: datetime) -> int:
        """收回租约到期的任务。

        Args:
            now: 当前时间。

        Returns:
            收回了多少条。
        """

        result = await self._session.execute(
            update(MemoryJobRow)
            .where(
                MemoryJobRow.state == Phase.RUNNING,
                MemoryJobRow.lease_until.is_not(None),
                # 到期即回收。回收后状态变为待领，旧执行器即使返回结果也无法提交。
                MemoryJobRow.lease_until <= now,
            )
            .values(state=Phase.READY.value, lease_until=None, updated_at=now)
        )
        return result.rowcount

    async def interrupted(self, now: datetime) -> int:
        """收回上次进程停下时还在执行的任务。

        Args:
            now: 当前时间。

        Returns:
            收回了多少条。
        """

        result = await self._session.execute(
            update(MemoryJobRow)
            .where(MemoryJobRow.state == Phase.RUNNING)
            .values(
                state=Phase.READY.value,
                available_at=now,
                lease_until=None,
                updated_at=now,
            )
        )
        return result.rowcount
