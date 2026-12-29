"""列出角色的对话，或读一条对话的概览。

列表与详情查询共用摘要字段，在同一次查询中读取当前窗口及最近消息时间。
对话仓储管理读会话，路由按响应模型组织列表或详情。
"""

from sqlalchemy import Row, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import NotFoundError

from contracts.conversation import ConversationSummary
from ..orm_models import ConversationRow, MessageRow, WindowRow, TurnRow


class ConversationListing:
    """按角色列对话，或按标识读一条的概览。

    列表要显示"聊到哪一段了"，所以当前窗口和最近消息时间一起查，不逐条补查。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于读取对话概览。"""
        self._session = session

    async def run(self, character_id: str) -> tuple[ConversationSummary, ...]:
        """列出一个角色的全部对话，从新到旧。

        Args:
            character_id: 角色标识。

        Returns:
            对话列表；这个角色还没有对话时为空。
        """

        rows = (
            await self._session.execute(
                self._overview()
                .where(ConversationRow.character_id == character_id)
                .order_by(ConversationRow.created_at.desc(), ConversationRow.conversation_id.desc())
            )
        ).all()
        return tuple(self._summary(row) for row in rows)

    async def one(self, conversation_id: str) -> ConversationSummary:
        """读一条对话的概览。

        Args:
            conversation_id: 对话标识。

        Returns:
            对话、当前窗口和最近消息时间。

        Raises:
            NotFoundError: 对话不存在。
        """

        row = (
            await self._session.execute(
                self._overview().where(ConversationRow.conversation_id == conversation_id)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError("对话不存在。")
        return self._summary(row)

    @staticmethod
    def _overview():
        """拼出对话概览的查询：一行对话加上它的当前窗口和最近消息时间。"""

        current_window_id = (
            select(WindowRow.window_id)
            .where(
                WindowRow.conversation_id == ConversationRow.conversation_id,
                WindowRow.status == "current",
            )
            .limit(1)
            .correlate(ConversationRow)
            .scalar_subquery()
        )
        last_message_at = (
            select(func.max(MessageRow.created_at))
            .join(TurnRow, TurnRow.turn_id == MessageRow.turn_id)
            .join(WindowRow, WindowRow.window_id == TurnRow.window_id)
            .where(WindowRow.conversation_id == ConversationRow.conversation_id)
            .correlate(ConversationRow)
            .scalar_subquery()
        )
        return select(
            ConversationRow.conversation_id,
            ConversationRow.character_id,
            ConversationRow.created_at,
            ConversationRow.sealed_at,
            current_window_id.label("current_window_id"),
            last_message_at.label("last_message_at"),
        )

    @staticmethod
    def _summary(row: Row) -> ConversationSummary:
        """把一行查询结果转成对话列表项。"""

        return ConversationSummary(
            conversation_id=row.conversation_id,
            character_id=row.character_id,
            created_at=row.created_at,
            sealed_at=row.sealed_at,
            current_window_id=row.current_window_id,
            last_message_at=row.last_message_at,
        )