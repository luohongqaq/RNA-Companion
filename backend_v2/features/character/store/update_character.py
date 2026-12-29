"""在写事务中更新角色登记表的名称与称呼。

仓储传入角色标识、新名称、称呼和更新时间。找不到登记记录时抛出业务错误。
名称冲突由仓储实现处理，配置文件的保存和恢复由角色服务负责。
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import NotFoundError

from .orm_models import CharacterRow


class CharacterIdentityUpdating:
    """改名称与称呼。

    角色的结构化配置存在清单文件里，这里只同步库里的两个展示字段，
    让列表和详情不用每次读文件。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """使用仓储已开启的数据库会话。"""
        self._session = session

    async def run(self, character_id: str, name: str, user_appellation: str, now: datetime) -> None:
        """写入新的名称与称呼。

        Args:
            character_id: 角色标识。
            name: 角色名。
            user_appellation: 角色怎么称呼用户。
            now: 修改时间。

        Raises:
            NotFoundError: 角色没有登记过。
        """

        row = await self._session.get(CharacterRow, character_id)
        if row is None:
            raise NotFoundError("角色不存在。")
        row.name = name
        row.user_appellation = user_appellation
        row.updated_at = now
