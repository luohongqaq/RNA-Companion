"""给窗口改名字。

对话服务先规范化标题，本脚本在仓储事务中核对窗口归属并写入标题。
返回更新后的窗口，提交由仓储负责。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import NotFoundError

from contracts.conversation import Window
from ..mappers import WindowMapper
from ..orm_models import WindowRow


class WindowRenaming:
    """改一个窗口的名字。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于更新窗口名称。"""
        self._session = session

    async def run(self, conversation_id: str, window_id: str, title: str | None) -> Window:
        """改名字并返回改完的窗口。

        Args:
            conversation_id: 对话标识。
            window_id: 窗口标识。
            title: 名字；None 表示没有名字。

        Returns:
            改完之后的窗口。

        Raises:
            NotFoundError: 窗口不存在，或它不属于这条对话。
        """
        row = await self._session.scalar(
            select(WindowRow).where(
                WindowRow.window_id == window_id,
                WindowRow.conversation_id == conversation_id,
            )
        )
        if row is None:
            raise NotFoundError("窗口不存在。")

        # 改名是最后写入者生效：没有版本号可比，也不需要回执——
        # 同一个名字重复提交，结果和提交一次相同。
        row.title = title
        return WindowMapper.from_row(row)
