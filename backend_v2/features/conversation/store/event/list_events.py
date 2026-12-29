"""按游标读取指定对话的下一页事件。

HTTP 补读和 SSE 断线续传共用这条查询。SQLiteConversationStore.list_events()
打开只读会话并传给本脚本。查询只取 event_id 大于游标的记录，按编号升序
返回 ConversationEvent，避免重连时重复发送客户端已收到的最后一条事件。

对话不存在时抛出 NotFoundError。对话存在但没有新事件时立即返回空列表，
让仓储先释放会话。等待新事件由 EventService.wait_for_events() 负责，
续传请求头的解析和 SSE 帧的构造见 app/routes/events.py。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import NotFoundError

from contracts.conversation import ConversationEvent
from ..mappers import ConversationEventMapper
from ..orm_models import ConversationEventRow, ConversationRow


class ConversationEventListing:
    """读某个游标之后的事件，按 event_id 递增。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于按游标补读对话事件。"""
        self._session = session

    async def run(
        self, conversation_id: str, after_event_id: int, limit: int,
    ) -> list[ConversationEvent]:
        """读一页事件。

        Args:
            conversation_id: 对话标识。
            after_event_id: 只返回这个标识之后的事件；0 表示从头。
            limit: 最多返回几条。

        Returns:
            事件列表，按 event_id 递增。

        Raises:
            NotFoundError: 对话不存在。
        """
        if await self._session.get(ConversationRow, conversation_id) is None:
            raise NotFoundError("对话不存在。")

        rows = await self._session.scalars(
            select(ConversationEventRow)
            .where(
                ConversationEventRow.conversation_id == conversation_id,
                ConversationEventRow.event_id > after_event_id,
            )
            .order_by(ConversationEventRow.event_id)
            .limit(limit)
        )
        return [ConversationEventMapper.from_row(row) for row in rows]
