"""按角色查最近一次聊天时间。

角色列表通过注入的查询取得各角色在所有对话中的最后一条消息时间。
查询按角色取消息时间最大值，没有消息的角色不出现在结果中，排序留给调用方。
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..orm_models import ConversationRow, MessageRow, WindowRow, TurnRow


class LastChatLookup:
    """查每个角色最近一条消息的时间。

    消息挂在回合、回合挂在窗口、窗口挂在对话上，所以要从对话一路 join 到消息。
    只查一次，按角色分组，避免角色多时逐条查询。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于查询角色最近聊天时间。"""
        self._session = session

    async def run(self, character_ids: Sequence[str]) -> dict[str, datetime]:
        """查最近一次聊天时间。

        Args:
            character_ids: 要查的角色。

        Returns:
            角色标识到最近一条消息时间的映射；没聊过天的角色不在结果里。
        """

        if not character_ids:
            return {}
        statement = (
            select(ConversationRow.character_id, func.max(MessageRow.created_at))
            .join(WindowRow, WindowRow.conversation_id == ConversationRow.conversation_id)
            .join(TurnRow, TurnRow.window_id == WindowRow.window_id)
            .join(MessageRow, MessageRow.turn_id == TurnRow.turn_id)
            .where(ConversationRow.character_id.in_(character_ids))
            .group_by(ConversationRow.character_id)
        )
        rows = (await self._session.execute(statement)).all()
        return {character_id: last for character_id, last in rows if last is not None}
