"""取一次生成要用的对话上下文：继承的尾部原文加本窗口自己的回合。

对话仓储传入读会话，查询按继承边界区分历史和当前输入。返回前驱窗口标识，
回复组装器在需要时通过回调读取摘要。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import NotFoundError

from contracts.conversation import ContextMessage, ConversationContext
from ..orm_models import ConversationRow, MessageRow, WindowRow, TurnRow


class TurnContextLoading:
    """把一条对话的消息分成"历史"和"当前输入"。

    历史由两段拼成：上一窗口里后继要继承的那几轮，和本窗口已经完成的回合。
    进过摘要的原文不再出现——摘要由消费方按前驱窗口另取。

    排序键和读消息接口一致：(turn_seq, message_seq)，保证送进模型的顺序就是用户
    看到的顺序。分堆用的 turn_id 是对话模块自己的概念，所以这一步留在这里做。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于组装回合上下文。"""
        self._session = session

    async def run(self, conversation_id: str, turn_id: str) -> ConversationContext:
        """取某一回合的上下文。

        Args:
            conversation_id: 对话标识。
            turn_id: 要回复的回合。

        Returns:
            历史与当前输入，都是从旧到新。

        Raises:
            NotFoundError: 对话不存在。
        """

        if await self._session.get(ConversationRow, conversation_id) is None:
            raise NotFoundError("对话不存在。")
        window = await self._session.scalar(
            select(WindowRow).where(
                WindowRow.conversation_id == conversation_id,
                WindowRow.status == "current",
            )
        )
        if window is None:
            return ConversationContext(history=(), current_input=())

        inherited = await self._inherited_messages(window)
        rows = (
            await self._session.execute(
                select(MessageRow.turn_id, MessageRow.role, MessageRow.content, MessageRow.created_at)
                .join(TurnRow, TurnRow.turn_id == MessageRow.turn_id)
                .where(TurnRow.window_id == window.window_id)
                .order_by(TurnRow.turn_seq, MessageRow.message_seq)
            )
        ).all()
        history = inherited + tuple(
            ContextMessage(role=row.role, content=row.content, created_at=row.created_at)
            for row in rows
            if row.turn_id != turn_id
        )
        current = tuple(
            ContextMessage(role=row.role, content=row.content, created_at=row.created_at)
            for row in rows
            if row.turn_id == turn_id
        )
        return ConversationContext(
            history=history,
            current_input=current,
            predecessor_window_id=window.predecessor_window_id,
        )

    async def _inherited_messages(self, window: WindowRow) -> tuple[ContextMessage, ...]:
        """读上一窗口里这一窗要继承的原文。

        Args:
            window: 当前窗口。

        Returns:
            继承的原文，从旧到新；没有继承内容时为空。
        """

        if window.predecessor_window_id is None or window.inherited_from_turn_seq is None:
            return ()
        rows = (
            await self._session.execute(
                select(MessageRow.role, MessageRow.content, MessageRow.created_at)
                .join(TurnRow, TurnRow.turn_id == MessageRow.turn_id)
                .where(
                    TurnRow.window_id == window.predecessor_window_id,
                    TurnRow.turn_seq >= window.inherited_from_turn_seq,
                    TurnRow.turn_state == "complete",
                )
                .order_by(TurnRow.turn_seq, MessageRow.message_seq)
            )
        ).all()
        return tuple(
            ContextMessage(role=row.role, content=row.content, created_at=row.created_at)
            for row in rows
        )