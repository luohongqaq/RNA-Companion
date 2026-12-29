"""读一个窗口已经用掉的对话空间。

对话仓储通过此查询汇总当前窗口已完成的回合与 token 数。
交接服务将用量交给压缩策略判定，未完成回合与继承材料不计入。
"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.conversation import WindowUsage
from ..orm_models import TurnRow


class WindowUsageReading:
    """按回合行累加窗口用量。

    只算完整轮：进行中的那一轮还没有最终台词，等它结束再进窗口。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于汇总窗口用量。"""
        self._session = session

    async def run(self, window_id: str) -> WindowUsage:
        """读一个窗口的用量。

        Args:
            window_id: 窗口标识。

        Returns:
            完整轮的轮数与对话 token 数。
        """

        turns, tokens = (
            await self._session.execute(
                select(
                    func.count(TurnRow.turn_id),
                    func.coalesce(func.sum(TurnRow.turn_token_count), 0),
                ).where(
                    TurnRow.window_id == window_id,
                    TurnRow.turn_state == "complete",
                )
            )
        ).one()
        return WindowUsage(dialogue_tokens=int(tokens), dialogue_turns=int(turns))
