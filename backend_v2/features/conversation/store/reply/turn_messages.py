"""读一个回合里的对话消息，按写入顺序。

回复执行器在计算本轮用量时，通过仓储按序取得角色、正文和时间。
这里保留库中的角色名，由执行器转换为模型角色并计入候选回复的用量。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..orm_models import MessageRow


class TurnMessagesReading:
    """取一个回合已经写进对话的消息。

    采用回复之前，回合里只有用户发来的消息；采用之后多一条角色回复。
    读回来的是 (角色, 正文, 落库时间)，角色用库里的名字。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于按回合读取消息。"""
        self._session = session

    async def run(self, turn_id: str) -> tuple[tuple[str, str, datetime], ...]:
        """读一个回合的消息。

        Args:
            turn_id: 回合标识。

        Returns:
            (角色, 正文, 落库时间) 序列，按写入顺序。
        """

        rows = (
            await self._session.execute(
                select(MessageRow.role, MessageRow.content, MessageRow.created_at)
                .where(MessageRow.turn_id == turn_id)
                .order_by(MessageRow.message_seq)
            )
        ).all()
        return tuple((row[0], row[1], row[2]) for row in rows)