"""取消一次还在等的封存。

交接服务先检查请求所属对话，脚本在仓储事务内仅更新待处理的请求。
已完成或已取消时返回空值，提交后由服务决定是否撤销摘要任务。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.conversation import SealRequest, SealState
from ..mappers import SealRequestMapper
from ..orm_models import SealRequestRow


class SealCancellation:
    """把 pending 的封存请求标成取消。

    只改这一行的状态：窗口、消息、摘要都不动，所以取消之后一切照原样继续。
    已经不是 pending 时返回 None，重复取消和"刚好完成"都按无事发生处理。

    Args:
        session: 调用方打开的事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于取消封存请求。"""
        self._session = session

    async def run(self, request_id: str, now: datetime) -> SealRequest | None:
        """取消一次封存。

        Args:
            request_id: 封存请求标识。
            now: 取消时间。

        Returns:
            取消后的请求；请求不存在或已经不在等时返回 None。
        """

        request = await self._session.scalar(
            select(SealRequestRow).where(
                SealRequestRow.request_id == request_id,
                SealRequestRow.state == SealState.PENDING.value,
            )
        )
        if request is None:
            return None

        request.state = SealState.CANCELLED.value
        request.finished_at = now
        await self._session.flush()
        return SealRequestMapper.from_row(request)