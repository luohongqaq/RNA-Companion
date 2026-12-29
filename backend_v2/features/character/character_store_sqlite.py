"""为角色登记表的查询和修改管理 SQLite 会话。

CharacterService 通过 CharacterStore 调用这里，具体查询和写入分给 store 下的脚本。
登记和改名由唯一约束兜底，冲突转为业务错误。文件移动或恢复由角色服务处理。
"""

from datetime import datetime

from sqlalchemy.exc import IntegrityError

from shared.errors import InvalidStateError

from infrastructure.sqlite import SQLiteDatabase

from .character_store import CharacterStore
from contracts.character import Character
from .store.create_character import CharacterCreation
from .store.find_character import CharacterNameLookup
from .store.get_character import CharacterGetter
from .store.list_characters import CharacterListing
from .store.update_character import CharacterIdentityUpdating


class SQLiteCharacterStore(CharacterStore):
    """用 ORM 访问 characters 表。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        """绑定已经打开的业务库。

        Args:
            database: 应用启动时打开的 SQLite。
        """

        self._database = database

    async def create_character(self, character: Character, now: datetime) -> None:
        """新建一个角色。

        Args:
            character: 要新建的角色。
            now: 登记时间。

        Raises:
            InvalidStateError: 角色已登记。
        """

        try:
            async with self._database.transaction() as session:
                await CharacterCreation(session).run(character, now)
        except IntegrityError as exc:
            # 唯一约束是最后一道保险：并发登记同名角色时，先到的那条留下。
            raise InvalidStateError("角色名已存在。") from exc

    async def find_character_by_name(self, name: str) -> Character | None:
        """按角色名查重。

        Args:
            name: 角色名。

        Returns:
            同名角色；没有时返回 None。
        """

        async with self._database.db_session() as session:
            return await CharacterNameLookup(session).run(name)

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

        try:
            async with self._database.transaction() as session:
                await CharacterIdentityUpdating(session).run(
                    character_id, name, user_appellation, now,
                )
        except IntegrityError as exc:
            # 服务层写文件之前已经查过重；这里是并发改名时的最后一道保险。
            raise InvalidStateError("角色名已存在。") from exc

    async def list_characters(self) -> list[Character]:
        """列出登记过的角色。

        Returns:
            按角色标识升序排列的角色。
        """

        async with self._database.db_session() as session:
            return await CharacterListing(session).run()

    async def get_character(self, character_id: str) -> Character:
        """按标识读取一个角色。

        Args:
            character_id: 角色标识。

        Returns:
            角色。

        Raises:
            NotFoundError: 角色没有登记过。
        """

        async with self._database.db_session() as session:
            return await CharacterGetter(session).run(character_id)
