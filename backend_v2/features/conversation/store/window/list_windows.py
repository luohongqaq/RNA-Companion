"""列出一页窗口。

仓储传入读会话、窗口序号和页大小。脚本限定所属对话并按序号倒序查询，
将下一页游标与窗口一起返回，分页范围由对话服务检查。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import NotFoundError

from contracts.conversation import WindowPage
from ..mappers import WindowMapper
from ..orm_models import ConversationRow, WindowRow


class WindowListing:
    """按序号从新到旧取一页窗口。

    游标是上一页最后一条的 window_seq。序号在一条对话内单调递增，
    所以"比它小的"就是更旧的，翻页不受时间戳重复和时钟回拨影响。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于分页读取窗口。"""
        self._session = session

    async def run(self, conversation_id: str, cursor: int | None, limit: int) -> WindowPage:
        """取一页窗口。

        Args:
            conversation_id: 对话标识。
            cursor: 上一页最后一条的序号；从头开始时不传。
            limit: 本页最多几条。

        Returns:
            本页窗口和下一页游标。

        Raises:
            NotFoundError: 对话不存在。
        """
        # 先确认对话存在：窗口列表为空是正常状态，对话不存在才是 404。
        if await self._session.get(ConversationRow, conversation_id) is None:
            raise NotFoundError("对话不存在。")

        statement = select(WindowRow).where(WindowRow.conversation_id == conversation_id)
        if cursor is not None:
            # 游标只在所属对话内解释：拿别的对话的序号查这里，只能查到本对话的行。
            statement = statement.where(WindowRow.window_seq < cursor)
        rows = list(
            await self._session.scalars(
                statement.order_by(WindowRow.window_seq.desc()).limit(limit + 1)
            )
        )

        # 多取一条就知道还有没有下一页，省掉一次 COUNT。
        has_more = len(rows) > limit
        page = rows[:limit]
        return WindowPage(
            items=tuple(WindowMapper.from_row(row) for row in page),
            next_cursor=page[-1].window_seq if has_more else None,
        )
