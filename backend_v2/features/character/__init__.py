"""装配正式角色服务，提供应用使用的公开入口。

应用在启动时调用迁移和构建函数，向导提交草稿时复用已建好的角色服务。
角色包的读取和校验由 resources 负责，回复与压缩使用的材料定义在 contracts.character。
"""

from pathlib import Path

from infrastructure.sqlite import SQLiteDatabase, SchemaMigrator

from .character_service import CharacterService, LastChatTimes
from .character_store_sqlite import SQLiteCharacterStore
from .domain.validation import Issue, Report
from .script.module_db_schema import CHARACTER_SCHEMA

__all__ = [
    "CHARACTER_SCHEMA",
    "CharacterService",
    "migrate",
    "Issue",
    "LastChatTimes",
    "Report",
    "SQLiteCharacterStore",
    "build_character_service",
]


def build_character_service(
    database: SQLiteDatabase,
    root: Path,
    last_chats: LastChatTimes | None = None,
) -> CharacterService:
    """用已打开的业务库创建角色服务。

    Args:
        database: 应用启动时打开的 SQLite。
        root: 角色包根目录。
        last_chats: 查角色最近聊天时间的方法；不给时列表按标识排序。

    Returns:
        已装配存储实现的角色服务。
    """

    return CharacterService(SQLiteCharacterStore(database), root, last_chats)


async def migrate(database: SQLiteDatabase) -> None:
    """升级角色模块拥有的表。"""
    await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
