"""按角色标识读取一条登记记录。

仓储提供只读会话，找不到角色时抛出业务错误。找到后通过 CharacterMapper 返回角色信息，
角色卡、提示词和图片由角色服务按登记路径另行读取。
"""

from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import NotFoundError

from contracts.character import Character
from .mappers import CharacterMapper
from .orm_models import CharacterRow


class CharacterGetter:
    """读取单个角色。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """使用仓储已开启的数据库会话。"""
        self._session = session

    async def run(self, character_id: str) -> Character:
        """按标识读取角色。

        Args:
            character_id: 角色标识。

        Returns:
            角色。

        Raises:
            NotFoundError: 角色没有登记过。
        """

        row = await self._session.get(CharacterRow, character_id)
        if row is None:
            raise NotFoundError("角色不存在。")
        return CharacterMapper.from_row(row)
