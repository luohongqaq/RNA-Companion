"""按角色名查找已登记的角色。

仓储调用此查询为登记和改名提供查重依据，未命中返回 None。
并发写入仍由数据库唯一约束把关，查询本身不会预留名称。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.character import Character
from .mappers import CharacterMapper
from .orm_models import CharacterRow


class CharacterNameLookup:
    """按角色名找角色。

    名字是用户能感知的身份：id 由服务生成，重复的名字才该被拦下来。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """使用仓储已开启的数据库会话。"""
        self._session = session

    async def run(self, name: str) -> Character | None:
        """按名字查角色。

        Args:
            name: 角色名。

        Returns:
            同名角色；没有时返回 None。
        """

        row = await self._session.scalar(select(CharacterRow).where(CharacterRow.name == name))
        return None if row is None else CharacterMapper.from_row(row)
