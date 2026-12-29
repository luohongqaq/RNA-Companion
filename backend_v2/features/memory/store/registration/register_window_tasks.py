"""原子写入一个封存窗口在一条链上的全部任务和登记标记。

日记按窗口和归属日去重，其他窗口的同日任务可以排队。排队顺序由扫描和领取
共同检查，不因一个日期繁忙而延后整个窗口。批内重复键仍触发事务回滚。
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import LIVE_JOB_STATES

from ...domain.job import MemoryTask
from ...domain.registration import MemoryChain, MemoryRegistration, RegistrationStatus
from ..orm_models import MemoryJobRow, MemoryRegistrationRow


class WindowTaskRegistration:
    """一个窗口在一链上的登记事务。

    Args:
        session: 已开启的写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入同时写入登记记录与任务的事务。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def run(
        self, registration: MemoryRegistration, tasks: Sequence[MemoryTask], now: datetime,
    ) -> RegistrationStatus:
        """登记这一窗这一链的全部任务。

        Args:
            registration: 登记记录。
            tasks: 要产出的任务；空列表表示这一链没有活，同样登记。
            now: 登记时间。

        Returns:
            新登记返回 CREATED，重复登记返回 EXISTS，非日记目标被占用时返回 BUSY。
        """

        # 先按窗口和链去重，防止登记已提交但事件尚未确认时重复排任务。
        registered = await self._session.scalar(
            select(MemoryRegistrationRow.window_id).where(
                MemoryRegistrationRow.window_id == registration.window_id,
                MemoryRegistrationRow.chain == registration.chain.value,
            )
        )
        if registered is not None:
            return RegistrationStatus.EXISTS
        # 日记、事件与用户画像均允许同目标排队等待，其他链遇到占用中的目标仍整批推迟。
        if registration.chain not in (
            MemoryChain.DAILY, MemoryChain.EVENT, MemoryChain.PROFILE,
        ) and await self._has_live_target(tasks):
            return RegistrationStatus.BUSY

        # 任务和登记记录一起提交。即使没有任务，也要留下已处理的记录。
        rows = [MemoryJobRow.schedule(registration, task, now) for task in tasks]
        self._session.add_all(rows)
        self._session.add(
            MemoryRegistrationRow.record(registration, [row.job_id for row in rows], now)
        )
        await self._session.flush()
        return RegistrationStatus.CREATED

    async def _has_live_target(self, tasks: Sequence[MemoryTask]) -> bool:
        """看这批任务的目标是不是还被待领或在途的同类任务占着。

        非日记链沿用同类型同目标只能有一条在途的约束。预查与
        插入之间不加锁，真的并发撞上时唯一索引兜底，整批回滚、下一轮重试。

        Args:
            tasks: 这一链要登记的任务。

        Returns:
            有目标被占着时返回 True，这一窗整批推迟。
        """

        pairs = sorted({(task.kind.value, task.target_key) for task in tasks})
        if not pairs:
            return False
        statement = (
            select(MemoryJobRow.job_id)
            .where(
                tuple_(MemoryJobRow.job_type, MemoryJobRow.target_key).in_(pairs),
                MemoryJobRow.state.in_(LIVE_JOB_STATES),
            )
            .limit(1)
        )
        return await self._session.scalar(statement) is not None
