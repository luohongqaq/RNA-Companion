"""按角色标识列出已经登记的角色。

仓储通过本查询获得顺序稳定的角色列表。最近聊天时间来自对话模块，
由角色服务通过注入的查询取得并完成排序，脚本只读取角色表。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.character import Character
from .mappers import CharacterMapper
from .orm_models import CharacterRow


class CharacterListing:
    """按标识列出全部角色。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """使用仓储已开启的数据库会话。"""
        self._session = session

    async def run(self) -> list[Character]:
        """列出角色。

        Returns:
            按 character_id 升序排列的角色；顺序固定，前端不用自己再排。
        """

        rows = await self._session.scalars(select(CharacterRow).order_by(CharacterRow.character_id))
        return [CharacterMapper.from_row(row) for row in rows]
