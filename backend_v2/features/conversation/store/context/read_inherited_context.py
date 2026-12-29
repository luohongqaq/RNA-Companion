"""读一个窗口的前驱和完整原文。

前驱摘要由压缩服务读取，对话仓储只提供窗口标识和原始轮次。
"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.conversation import InheritedSource

from ..orm_models import WindowRow, TurnRow
from .read_window_source import WindowSourceReading


class InheritedContextReading:
    """读前驱窗口的原始轮次。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """保存调用方提供的读会话。

        Args:
            session: 对话仓储打开的数据库会话。
        """
        self._session = session

    async def run(self, window_id: str) -> InheritedSource | None:
        """读一个窗口继承来的材料。

        Args:
            window_id: 窗口标识。

        Returns:
            前驱窗口和完整轮次；没有前驱时返回 None。
        """

        window = await self._session.scalar(
            select(WindowRow).where(WindowRow.window_id == window_id)
        )
        return await self.read_predecessor(window.predecessor_window_id if window else None)

    async def read_predecessor(self, predecessor_id: str | None) -> InheritedSource | None:
        """由已知的前驱标识读取原文，避免重复查询本窗。

        Args:
            predecessor_id: 本窗的直接前驱标识。

        Returns:
            前驱窗口的完整轮次，没有前驱时返回 None。
        """
        if predecessor_id is None:
            return None

        last_turn_seq = await self._session.scalar(
            select(func.coalesce(func.max(TurnRow.turn_seq), 0)).where(
                TurnRow.window_id == predecessor_id,
                TurnRow.turn_state == "complete",
            )
        )
        turns = await WindowSourceReading(self._session).run(
            predecessor_id, int(last_turn_seq),
        )

        return InheritedSource(
            predecessor_window_id=predecessor_id,
            through_seq=int(last_turn_seq),
            complete_turns=turns,
        )
