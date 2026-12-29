"""按登记时间扫描已到执行时间的待领摘要任务。

仓储向调度器返回有限数量的候选，以来源窗口标识作为串行键。
扫描不修改任务状态，执行权由领取脚本在写事务中确认。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobCandidate, Phase

from .orm_models import CompactionJobRow


class CompactionJobScanning:
    """按登记顺序列出待领任务，带出串行键。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于扫描待领摘要任务。"""
        self._session = session

    async def run(self, now: datetime, limit: int) -> list[JobCandidate]:
        """列出当前可以领取的任务。

        Args:
            now: 当前时间。
            limit: 最多返回几条。

        Returns:
            候选任务，串行键是来源窗口标识。
        """

        rows = await self._session.execute(
            select(CompactionJobRow.job_id, CompactionJobRow.window_id)
            .where(CompactionJobRow.state == Phase.READY, CompactionJobRow.available_at <= now)
            .order_by(CompactionJobRow.created_at)
            .limit(limit)
        )
        return [JobCandidate(job_id=row[0], serial_key=row[1]) for row in rows]
