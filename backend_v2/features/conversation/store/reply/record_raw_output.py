"""把模型返回的原文记在任务行上。

解析失败时尽力保留诊断原文。成功生成的原文由阶段推进脚本一起提交。
写入同时核对运行状态与领取代次，避免已取消或被接管的任务收到旧执行者的结果。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import Phase
from ..orm_models import ReplyJobRow


class RawOutputRecording:
    """记下这一次生成模型到底写了什么。

    只写当前领取代次那一行：任务被接管之后，旧执行者的原文不该盖掉新的。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于保存本次模型原文。"""
        self._session = session

    async def run(
        self, job_id: str, retry_count: int, raw: str | None, now: datetime,
    ) -> None:
        """写原文。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的领取代次。
            raw: 模型返回的原文；没有时什么都不写。
            now: 写入时间。
        """

        if raw is None:
            return
        # 状态和代次一起比对：任务被作废或取消时代次不会变，只比代次会让
        # 旧执行者把原文写到已经结束的行上，再被下一代继承。
        await self._session.execute(
            update(ReplyJobRow)
            .where(
                ReplyJobRow.job_id == job_id,
                ReplyJobRow.state == Phase.RUNNING,
                ReplyJobRow.retry_count == retry_count,
            )
            .values(raw_output=raw, updated_at=now)
        )
