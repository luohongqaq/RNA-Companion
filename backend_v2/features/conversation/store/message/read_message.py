"""按消息标识读取单条消息及其所属对话与角色标识。

由 `SQLiteConversationStore.read_message()` 在只读会话中调用，供外部模块
（如语音合成）在不触碰对话表的前提下获取单条回复正文与表情。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.conversation import MessageRecord

from ..orm_models import ConversationRow, MessageRow, TurnRow, WindowRow


class MessageReading:
    """按消息标识查询单条消息公开视图。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话。"""
        self._session = session

    async def run(self, message_id: str) -> MessageRecord | None:
        """查询指定消息及其所属对话和角色标识。

        Args:
            message_id: 消息唯一标识。

        Returns:
            消息只读视图；消息不存在时返回 None。
        """
        row = (
            await self._session.execute(
                select(
                    MessageRow.message_id,
                    ConversationRow.conversation_id,
                    ConversationRow.character_id,
                    MessageRow.role,
                    MessageRow.content,
                    MessageRow.pose_name,
                    MessageRow.expression_name,
                    MessageRow.response_ja,
                )
                .join(TurnRow, MessageRow.turn_id == TurnRow.turn_id)
                .join(WindowRow, TurnRow.window_id == WindowRow.window_id)
                .join(ConversationRow, WindowRow.conversation_id == ConversationRow.conversation_id)
                .where(MessageRow.message_id == message_id)
            )
        ).first()
        if row is None:
            return None
        return MessageRecord(
            message_id=row.message_id,
            conversation_id=row.conversation_id,
            character_id=row.character_id,
            role=row.role,
            content=row.content,
            pose_name=row.pose_name,
            expression_name=row.expression_name,
            response_ja=row.response_ja,
        )
