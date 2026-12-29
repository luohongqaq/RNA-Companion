"""按优先级和登记顺序列出所有启用类型中可以领取的任务。

扫描不修改任务状态。按启用类型组合领取条件，写租约时再由领取脚本复核。
"""

from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobCandidate, Phase

from ...domain.job import MemoryTaskKind
from .job_rules_registry import build_job_rules
from ..orm_models import MemoryJobRow


class MemoryJobScanning:
    """列出待领任务，带出派发串行键。

    Args:
        session: 已开启的只读会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入扫描待领任务的只读会话。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session
        self._job_rules = build_job_rules(session)

    async def run(
        self, kinds: frozenset[MemoryTaskKind], now: datetime, limit: int,
    ) -> list[JobCandidate]:
        """列出当前可以领取的任务。

        Args:
            kinds: 已启用的任务类型。
            now: 当前时间。
            limit: 最多返回几条。

        Returns:
            候选任务；串行键由登记时按业务目标给定。
        """

        if not kinds:
            return []
        # 每个条件只约束对应类型，防止某一类的放行条件绕过其他类型的限制。
        conditions = [
            (MemoryJobRow.job_type == kind) & self._job_rules[kind].claim_condition(now)
            for kind in kinds
        ]
        rows = await self._session.execute(
            select(MemoryJobRow.job_id, MemoryJobRow.serial_key)
            .where(
                or_(*conditions),
                MemoryJobRow.state == Phase.READY,
                MemoryJobRow.available_at <= now,
            )
            .order_by(
                MemoryJobRow.priority.desc(),
                MemoryJobRow.available_at,
                MemoryJobRow.created_at,
            )
            .limit(limit)
        )
        return [JobCandidate(job_id=row[0], serial_key=row[1]) for row in rows]
