"""验证 ORM 模型与建表脚本描述同一套结构。

结构以 module_db_schema.py 的建表脚本为准，模型是可读写的第二份描述。
两边一旦漂移，读写的列和索引就和真实库对不上，所以用测试卡住。

只比对影响读写的部分：列、外键、唯一约束、索引。
CHECK 约束不比对——它由真实库执行，模型里写错不会改变生产行为，
而反向漏写也只是少一层库内校验，不影响查询。
"""

import sqlite3
from contextlib import closing
from pathlib import Path

from sqlalchemy import create_engine, text

from features.character import CHARACTER_SCHEMA
from features.character.store.orm_models import CharacterRow  # noqa: F401  导入即注册模型
from features.context_compaction import migrate as migrate_compaction
from features.context_compaction.store.orm_models import CompactionJobRow, ContextSnapshotRow  # noqa: F401
from features.conversation import CONVERSATION_SCHEMA
from features.conversation.store.orm_models import (  # noqa: F401  导入即注册模型
    ConversationEventRow, ConversationRow, MessageRow,
    ReplyJobRow, RequestReceiptRow, WindowRow, TurnRow,
)
from features.memory import MEMORY_SCHEMA
from features.memory.store.orm_models import (  # noqa: F401
    MemoryDailyRow, MemoryDocumentVersionRow, MemoryEventCardRow,
    MemoryJobRow, MemoryRegistrationRow, UserProfileFactRow,
)
from infrastructure.sqlite import Base, SchemaMigrator, open_sqlite


TABLES = (
    "characters", "conversations", "windows", "turns", "messages",
    "reply_jobs", "request_receipts", "conversation_events", "seal_requests", "window_sealed_events",
    "context_jobs", "context_snapshots",
    "memory_registrations", "memory_jobs",
    "memory_dailies", "memory_event_cards", "memory_document_versions", "user_profile_facts",
)


def describe(connection: sqlite3.Connection, table: str) -> dict:
    """把一张表的结构描述成可比较的字典。

    Args:
        connection: 已打开的 SQLite 连接。
        table: 表名。

    Returns:
        列、外键、唯一约束和非唯一索引的描述。
    """
    columns = []
    for row in connection.execute(f"PRAGMA table_info('{table}')"):
        # row: cid, name, type, notnull, dflt_value, pk
        name, column_type, not_null, primary_key = row[1], (row[2] or "").upper(), bool(row[3]), bool(row[5])
        # 主键列在 SQLite 里本来就非空，建表语句写不写 NOT NULL 都不影响语义，这里统一忽略。
        columns.append((name, column_type, None if primary_key else not_null))

    foreign_keys = sorted(
        (row[2], row[3], row[4]) for row in connection.execute(f"PRAGMA foreign_key_list('{table}')")
    )

    uniques: set[tuple] = set()
    indexes: set[tuple] = set()
    for row in connection.execute(f"PRAGMA index_list('{table}')"):
        index_name, unique = row[1], bool(row[2])
        parts = tuple(part[2] for part in connection.execute(f"PRAGMA index_info('{index_name}')"))
        sql = connection.execute("SELECT sql FROM sqlite_schema WHERE name = ?", (index_name,)).fetchone()
        partial = bool(sql and sql[0] and " WHERE " in sql[0].upper())
        (uniques if unique else indexes).add((parts, partial))

    return {
        "columns": columns,
        "foreign_keys": foreign_keys,
        "uniques": uniques,
        "indexes": indexes,
    }


async def test_models_match_migration_scripts(tmp_path):
    migrated_path = tmp_path / "migrated.db"
    async with open_sqlite(migrated_path) as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA, CONVERSATION_SCHEMA, MEMORY_SCHEMA))
        async with database.db_session() as session:
            tables = await session.execute(text(
                "SELECT name FROM sqlite_schema WHERE name IN ('context_jobs', 'context_snapshots')"
            ))
            assert tables.all() == []
        await migrate_compaction(database)

    modelled_path = tmp_path / "modelled.db"
    modelled = create_engine(f"sqlite:///{modelled_path}")
    Base.metadata.create_all(modelled)
    modelled.dispose()

    with closing(sqlite3.connect(migrated_path)) as migrated, closing(sqlite3.connect(modelled_path)) as modelled_connection:
        for table in TABLES:
            assert describe(migrated, table) == describe(modelled_connection, table), (
                f"表 {table} 的模型与建表脚本不一致：\n"
                f"  建表脚本：{describe(migrated, table)}\n"
                f"  模型：    {describe(modelled_connection, table)}"
            )
