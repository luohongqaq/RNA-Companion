"""按对话查询最近若干个已正式采用的回合标识。

由 `SQLiteConversationStore.list_recent_adopted_turn_ids` 调用，供在线记忆召回
在不跨模块查表的前提下读取最近 3 个已采用回合的历史召回轨迹，确保未采用或
已取消回合不会污染近期选材记忆。
"""

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..orm_models import TurnRow, WindowRow


class RecentAdoptedTurnsListing:
    """读取指定对话下最近若干个已正式采用（`turn_state='complete'`）的回合标识。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定当前只读数据库会话。

        Args:
            session: 对话仓储开启的异步只读会话。
        """
        self._session = session

    async def run(
        self,
        conversation_id: str,
        *,
        before_turn_id: str | None = None,
        limit: int = 3,
    ) -> tuple[str, ...]:
        """按窗口与回合序号倒序取出最近已采用回合，再按从旧到新顺序返回。

        Args:
            conversation_id: 所属对话标识。
            before_turn_id: 可选排除的当前回合标识；传入时仅返回早于该回合的已采用回合。
            limit: 最多返回的已采用回合数，默认为 3。

        Returns:
            按时间从旧到新排列的已采用 `turn_id` 元组。
        """
        if limit <= 0:
            return ()

        statement = (
            select(TurnRow.turn_id)
            .join(WindowRow, TurnRow.window_id == WindowRow.window_id)
            .where(
                WindowRow.conversation_id == conversation_id,
                TurnRow.turn_state == "complete",
                TurnRow.accepted_message_id.is_not(None),
            )
            .order_by(desc(WindowRow.window_seq), desc(TurnRow.turn_seq))
            .limit(limit)
        )
        if before_turn_id is not None:
            statement = statement.where(TurnRow.turn_id != before_turn_id)

        rows = (await self._session.execute(statement)).scalars().all()
        # 查询时倒序取最新 N 条，返回前反转为从旧到新，方便召回提示词按时间顺序展示。
        return tuple(reversed(rows))
