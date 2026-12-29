"""验证数据库新建、升级、回滚与版本拒绝。"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite


CREATE_ITEMS = "CREATE TABLE demo_items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
ADD_NOTE = "ALTER TABLE demo_items ADD COLUMN note TEXT"

FIRST = ModuleSchema(name="demo", versions=((CREATE_ITEMS,),))
SECOND = ModuleSchema(name="demo", versions=((CREATE_ITEMS,), (ADD_NOTE,)))

CREATE_PARENT = "CREATE TABLE demo_parent (id INTEGER PRIMARY KEY, name TEXT UNIQUE)"
CREATE_CHILD = (
    "CREATE TABLE demo_child"
    " (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES demo_parent(id))"
)
REBUILD_PARENT = (
    "CREATE TABLE demo_parent_new (id INTEGER PRIMARY KEY, name TEXT, note TEXT)",
    "INSERT INTO demo_parent_new (id, name) SELECT id, name FROM demo_parent",
    "DROP TABLE demo_parent",
    "ALTER TABLE demo_parent_new RENAME TO demo_parent",
)
REBUILDING = ModuleSchema(
    name="demo",
    versions=((CREATE_PARENT, CREATE_CHILD), REBUILD_PARENT),
    rebuilds=(2,),
)


def ledger(path: Path) -> dict[str, int]:
    """读取版本台账。

    Args:
        path: 业务库路径。

    Returns:
        模块名到已应用版本的映射。
    """
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute("SELECT module, version FROM schema_versions").fetchall()
    return dict(rows)


def columns(path: Path, table: str) -> set[str]:
    """读取一张表的列名。

    Args:
        path: 业务库路径。
        table: 表名。

    Returns:
        列名集合。
    """
    with closing(sqlite3.connect(path)) as connection:
        return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def tables(path: Path) -> set[str]:
    """读取库里的表名。

    Args:
        path: 业务库路径。

    Returns:
        表名集合。
    """
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


async def test_empty_database_reaches_latest_version(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((SECOND,))

    assert columns(path, "demo_items") == {"id", "name", "note"}
    assert ledger(path) == {"demo": 2}


async def test_apply_twice_changes_nothing(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        migrator = SchemaMigrator(database)
        await migrator.apply((SECOND,))
        await migrator.apply((SECOND,))

    assert ledger(path) == {"demo": 2}


async def test_upgrade_keeps_existing_rows(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((FIRST,))
    async with open_sqlite(path) as database:
        async with database.transaction() as session:
            await session.execute(text("INSERT INTO demo_items (id, name) VALUES (1, 'kept')"))
        await SchemaMigrator(database).apply((SECOND,))

    assert ledger(path) == {"demo": 2}
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute("SELECT id, name, note FROM demo_items").fetchall()
    assert rows == [(1, "kept", None)]


async def test_rebuild_can_replace_a_table_others_reference(tmp_path):
    path = tmp_path / "app.db"
    original = ModuleSchema(name="demo", versions=((CREATE_PARENT, CREATE_CHILD),))
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((original,))
        async with database.transaction() as session:
            await session.execute(text("INSERT INTO demo_parent (id, name) VALUES (1, 'kept')"))
            await session.execute(text("INSERT INTO demo_child (id, parent_id) VALUES (1, 1)"))

        await SchemaMigrator(database).apply((REBUILDING,))

        async with database.db_session() as session:
            assert (await session.execute(text("SELECT id, name FROM demo_parent"))).all() == [(1, "kept")]
            assert (await session.execute(text("SELECT count(*) FROM demo_child"))).scalar_one() == 1
            assert (await session.execute(text("PRAGMA foreign_key_check"))).all() == []

        # 外键检查在事务结束后恢复：指不到父表的子行插不进去。
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                await session.execute(text("INSERT INTO demo_child (id, parent_id) VALUES (2, 999)"))


async def test_failed_upgrade_rolls_back_tables_and_version(tmp_path):
    path = tmp_path / "app.db"
    # 第二个语句重复建表：真实迁移里最常见的失误，建表成功了却在后面炸。
    broken = ModuleSchema(name="demo", versions=((CREATE_ITEMS, CREATE_ITEMS),))

    async with open_sqlite(path) as database:
        with pytest.raises(OperationalError, match="already exists"):
            await SchemaMigrator(database).apply((broken,))

    assert "demo_items" not in tables(path)
    assert ledger(path) == {}


async def test_database_newer_than_code_is_rejected(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((SECOND,))
    async with open_sqlite(path) as database:
        with pytest.raises(RuntimeError, match="高于代码支持的"):
            await SchemaMigrator(database).apply((FIRST,))
