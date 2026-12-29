"""在当前写事务中登记一个角色。

仓储传入角色和登记时间。已有相同标识时拒绝重复登记，名称唯一性冲突由仓储统一处理。
角色包在磁盘上的放置和失败恢复由角色服务负责。
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import InvalidStateError

from contracts.character import Character
from .orm_models import CharacterRow


class CharacterCreation:
    """新建角色。

    登记只有这一种：一定新建。已存在的角色不在这里覆盖——改配置走改配置的接口，
    两条路分开，避免"再登记一次"变成静默改数据。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """使用仓储已开启的数据库会话。"""
        self._session = session

    async def run(self, character: Character, now: datetime) -> None:
        """写入一个角色。

        Args:
            character: 要新建的角色。
            now: 登记时间。

        Raises:
            InvalidStateError: 角色已登记。
        """

        if await self._session.get(CharacterRow, character.character_id) is not None:
            raise InvalidStateError("角色已登记。")
        self._session.add(CharacterRow(
            character_id=character.character_id,
            name=character.name,
            user_appellation=character.user_appellation,
            resource_path=character.resource_path,
            registered_at=now,
            updated_at=now,
        ))
