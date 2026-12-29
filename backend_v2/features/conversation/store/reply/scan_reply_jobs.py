"""扫描已到可执行时间的候选回复任务。

调度器通过仓储按优先级和登记顺序取得到期候选，只读取任务标识与串行键。
扫描不占用租约，是否能执行由 claim_reply_job 在写事务中判定。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobCandidate, Phase

from ..orm_models import ReplyJobRow, WindowRow, TurnRow


class ReplyJobScanning:
    """按优先级和时间列出待领任务，带出串行键。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于扫描待领回复任务。"""
        self._session = session

    async def run(self, now: datetime, limit: int) -> list[JobCandidate]:
        """列出当前可以领取的任务。

        Args:
            now: 当前时间。
            limit: 最多返回几条。

        Returns:
            候选任务，串行键是对话标识。
        """
        rows = await self._session.execute(
            select(ReplyJobRow.job_id, WindowRow.conversation_id)
            .join(TurnRow, TurnRow.turn_id == ReplyJobRow.turn_id)
            .join(WindowRow, WindowRow.window_id == TurnRow.window_id)
            .where(ReplyJobRow.state == Phase.READY, ReplyJobRow.available_at <= now)
            # 优先级高的先做；同一优先级按登记顺序，保证扫描结果稳定。
            .order_by(ReplyJobRow.priority.desc(), ReplyJobRow.created_at)
            .limit(limit)
        )
        return [JobCandidate(job_id=row[0], serial_key=row[1]) for row in rows]
