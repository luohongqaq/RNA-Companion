"""声明角色服务读写登记信息所需的持久化操作。

角色服务通过这个端口查重、登记和读取角色，传递 Character 和普通值。
角色卡和图片仍在角色包目录中，数据库连接与事务由 character_store_sqlite.py 管理。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from contracts.character import Character


class CharacterStore(ABC):
    """character 的持久化入口。"""

    @abstractmethod
    async def create_character(self, character: Character, now: datetime) -> None:
        """新建一个角色；已存在时报冲突，不覆盖。

        Args:
            character: 要新建的角色。
            now: 登记时间。

        Raises:
            InvalidStateError: 角色已登记。
        """

    @abstractmethod
    async def find_character_by_name(self, name: str) -> Character | None:
        """按角色名查重。

        Args:
            name: 角色名。

        Returns:
            同名角色；没有时返回 None。
        """

    @abstractmethod
    async def update_character_identity(
        self, character_id: str, name: str, user_appellation: str, now: datetime,
    ) -> None:
        """改角色的名称与称呼。

        Args:
            character_id: 角色标识。
            name: 角色名。
            user_appellation: 角色怎么称呼用户。
            now: 修改时间。

        Raises:
            NotFoundError: 角色没有登记过。
            InvalidStateError: 角色名已被别的角色占用。
        """

    @abstractmethod
    async def list_characters(self) -> list[Character]:
        """列出登记过的角色。

        Returns:
            角色列表，按角色标识升序；"最近聊天"的排序由服务层决定。
        """

    @abstractmethod
    async def get_character(self, character_id: str) -> Character:
        """按标识读取一个角色。

        Args:
            character_id: 角色标识。

        Returns:
            角色。

        Raises:
            NotFoundError: 角色没有登记过。
        """
