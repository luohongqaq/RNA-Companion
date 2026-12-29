"""按整条对话或指定窗口读取一页历史消息。

对话仓储传入读会话和已解析的位置。查询多取一条判断能否继续前翻，
用本页最旧消息的位置编码游标，按时间正序返回公开消息页。
会话由仓储释放，下一次请求的游标校验由消息服务负责。
"""

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import NotFoundError

from contracts.conversation import MessagePage
from ...domain.message import MessageCursor
from ..mappers import MessageMapper
from ..orm_models import ConversationRow, MessageRow, WindowRow, TurnRow


class MessageListing:
    """从新到旧取一页消息，返回前翻成从旧到新。

    排序键是 (window_seq, turn_seq, message_seq)。只传 window_id 时窗口是过滤条件，
    不传时窗口不参与过滤——同一个查询，两种读法，窗口边界在结果里看不出来。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于分页读取消息。"""
        self._session = session

    async def run(
        self,
        conversation_id: str,
        window_id: str | None,
        cursor: MessageCursor | None,
        limit: int,
    ) -> MessagePage:
        """取一页消息。

        Args:
            conversation_id: 对话标识。
            window_id: 只读这一段窗口；None 表示整条对话。
            cursor: 上一页最旧一条的游标；从头开始时不传。
            limit: 本页最多几条。

        Returns:
            本页消息，以及相邻窗口的标识。

        Raises:
            NotFoundError: 对话或窗口不存在。
        """
        older_window_id: str | None = None
        newer_window_id: str | None = None

        if window_id is None:
            if await self._session.get(ConversationRow, conversation_id) is None:
                raise NotFoundError("对话不存在。")
        else:
            window = await self._session.scalar(
                select(WindowRow).where(
                    WindowRow.window_id == window_id,
                    WindowRow.conversation_id == conversation_id,
                )
            )
            if window is None:
                raise NotFoundError("窗口不存在。")
            # 相邻窗口按序号找，不假设序号连续：交接失败留下的空号也不会让翻页断掉。
            older_window_id = await self._session.scalar(
                select(WindowRow.window_id)
                .where(
                    WindowRow.conversation_id == conversation_id,
                    WindowRow.window_seq < window.window_seq,
                )
                .order_by(WindowRow.window_seq.desc())
                .limit(1)
            )
            newer_window_id = await self._session.scalar(
                select(WindowRow.window_id)
                .where(
                    WindowRow.conversation_id == conversation_id,
                    WindowRow.window_seq > window.window_seq,
                )
                .order_by(WindowRow.window_seq)
                .limit(1)
            )

        statement = (
            select(MessageRow, TurnRow.turn_seq, WindowRow.window_seq)
            .join(TurnRow, TurnRow.turn_id == MessageRow.turn_id)
            .join(WindowRow, WindowRow.window_id == TurnRow.window_id)
            .where(WindowRow.conversation_id == conversation_id)
        )
        if window_id is not None:
            statement = statement.where(WindowRow.window_id == window_id)
        if cursor is not None:
            # 行值比较（SQLite 3.15 起支持）：三段一起比才和排序键对得上。
            statement = statement.where(
                tuple_(WindowRow.window_seq, TurnRow.turn_seq, MessageRow.message_seq)
                < (cursor.window_seq, cursor.turn_seq, cursor.message_seq)
            )
        rows = list(
            await self._session.execute(
                statement.order_by(
                    WindowRow.window_seq.desc(),
                    TurnRow.turn_seq.desc(),
                    MessageRow.message_seq.desc(),
                ).limit(limit + 1)
            )
        )

        # 多取一条判断还有没有更旧的，省掉一次 COUNT。
        has_more = len(rows) > limit
        page = rows[:limit]
        next_cursor = None
        if has_more:
            oldest = page[-1]
            next_cursor = MessageCursor(
                window_seq=int(oldest[2]),
                turn_seq=int(oldest[1]),
                message_seq=int(oldest[0].message_seq),
            ).encode()

        return MessagePage(
            window_id=window_id,
            older_window_id=older_window_id,
            newer_window_id=newer_window_id,
            # 查询按倒序取，交给调用方时翻成正序：界面从上往下就是时间顺序。
            items=tuple(MessageMapper.from_row(row[0]) for row in reversed(page)),
            next_cursor=next_cursor,
        )
