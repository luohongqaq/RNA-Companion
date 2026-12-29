"""把一次生成要用的输入冻结到任务上。

执行器通过回复任务仓储保存并读回组装好的输入，重试时沿用首次冻结的内容。
重复写入只在已有内容一致时视为成功，输入的序列化格式由回复模块维护。
"""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import Phase
from ..orm_models import ReplyJobRow


class ReplyInputFreezing:
    """第一次执行时写下冻结输入；之后的重试只复用它。

    写入带上领取代次：任务被接管之后，原来的执行者不该再改这一行。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于首次保存回复输入。"""
        self._session = session

    async def run(
        self, job_id: str, retry_count: int, payload: str, now: datetime,
    ) -> bool:
        """冻结一条任务的输入。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的领取代次。
            payload: 冻结内容本身。
            now: 写入时间。

        Returns:
            写成功或已经冻结过同样内容时为 True；任务已经不归这次执行时为 False。
        """

        result = await self._session.execute(
            update(ReplyJobRow)
            .where(
                ReplyJobRow.job_id == job_id,
                ReplyJobRow.state == Phase.RUNNING,
                ReplyJobRow.retry_count == retry_count,
                ReplyJobRow.frozen_input.is_(None),
            )
            .values(frozen_input=payload, updated_at=now)
        )
        if result.rowcount:
            return True
        # 已经冻结过（重试的第一次执行失败之后）：内容一致就算成功，不一致说明
        # 有人动过这一行，交给调用方按失败处理。
        existing = await self._session.scalar(
            select(ReplyJobRow.frozen_input).where(
                ReplyJobRow.job_id == job_id,
                ReplyJobRow.retry_count == retry_count,
            )
        )
        return existing == payload


class FrozenInputLoading:
    """读回一条任务上冻结的输入。

    和写入分开：领取只决定"谁跑"，冻结内容是"跑什么"，执行器需要时再读。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于恢复已冻结的输入。"""
        self._session = session

    async def run(self, job_id: str) -> str | None:
        """读冻结内容。

        Args:
            job_id: 任务标识。

        Returns:
            冻结内容；这条任务还没冻结过时为 None。
        """

        return await self._session.scalar(
            select(ReplyJobRow.frozen_input).where(ReplyJobRow.job_id == job_id)
        )
