"""读封存请求：最新一条、指定一条，或某个窗口正在等的那一条。

交接服务通过仓储查询最近进度、重放指定请求或查找待封存窗口。
脚本只读取并映射请求，摘要调度和窗口切换由交接服务协调。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.conversation import SealRequest, SealState
from ..mappers import SealRequestMapper
from ..orm_models import SealRequestRow


class SealStateReading:
    """按对话、请求或窗口读封存请求。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于查询封存进度。"""
        self._session = session

    async def run(self, conversation_id: str) -> SealRequest | None:
        """读一条对话最近一次封存请求。

        Args:
            conversation_id: 对话标识。

        Returns:
            最近一次请求；一次都没发起过时为 None。
        """

        row = await self._session.scalar(
            select(SealRequestRow)
            .where(SealRequestRow.conversation_id == conversation_id)
            .order_by(SealRequestRow.created_at.desc(), SealRequestRow.request_id.desc())
            .limit(1)
        )
        return None if row is None else SealRequestMapper.from_row(row)

    async def list_pending(self) -> tuple[SealRequest, ...]:
        """读取启动时仍需核对摘要状态的封存请求。"""
        rows = await self._session.scalars(
            select(SealRequestRow).where(SealRequestRow.state == SealState.PENDING.value)
        )
        return tuple(SealRequestMapper.from_row(row) for row in rows)

    async def one(self, request_id: str) -> SealRequest | None:
        """按标识读一条封存请求。

        Args:
            request_id: 封存请求标识。

        Returns:
            封存请求；不存在时为 None。
        """

        row = await self._session.get(SealRequestRow, request_id)
        return None if row is None else SealRequestMapper.from_row(row)

    async def pending(self, window_id: str) -> SealRequest | None:
        """读一个窗口正在等的封存请求。

        Args:
            window_id: 窗口标识。

        Returns:
            还在等的请求；没有时为 None。
        """

        row = await self._session.scalar(
            select(SealRequestRow).where(
                SealRequestRow.window_id == window_id,
                SealRequestRow.state == SealState.PENDING.value,
            )
        )
        return None if row is None else SealRequestMapper.from_row(row)
