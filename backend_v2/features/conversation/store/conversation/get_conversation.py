"""按标识取回一条对话。

对话仓储提供读会话，本脚本校验对话存在并返回公开的对话身份。
回复和压缩所需的查询回调由上下文服务提供。
"""

from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import NotFoundError

from contracts.conversation import Conversation
from ..mappers import ConversationMapper
from ..orm_models import ConversationRow


class ConversationLoading:
    """按标识读一条对话。

    装配处用它把对话标识换成角色标识：生成回复时手里只有对话。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于按标识查询对话。"""
        self._session = session

    async def run(self, conversation_id: str) -> Conversation:
        """读一条对话。

        Args:
            conversation_id: 对话标识。

        Returns:
            对话。

        Raises:
            NotFoundError: 对话不存在。
        """

        row = await self._session.get(ConversationRow, conversation_id)
        if row is None:
            raise NotFoundError("对话不存在。")
        return ConversationMapper.from_row(row)
