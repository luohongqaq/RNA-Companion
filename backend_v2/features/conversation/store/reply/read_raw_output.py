"""读取采用阶段需要的模型原文。

回复执行器按任务标识取出生成阶段保存的字符串，交给回复模块重新解析。
本脚本不调用模型也不写消息，最终写入由采用脚本负责。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..orm_models import ReplyJobRow


class RawOutputLoading:
    """读一条任务上记下的模型原文。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于读取模型回复原文。"""
        self._session = session

    async def run(self, job_id: str) -> str | None:
        """读模型原文。

        Args:
            job_id: 任务标识。

        Returns:
            模型原文；还没写过或任务不存在时为 None。
        """
        return await self._session.scalar(
            select(ReplyJobRow.raw_output).where(ReplyJobRow.job_id == job_id)
        )
