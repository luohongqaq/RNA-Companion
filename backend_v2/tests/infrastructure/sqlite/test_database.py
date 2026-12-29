"""验证 SQLite 连接、事务和关闭。"""

import asyncio
import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from infrastructure.sqlite.database import SQLiteDatabase


@pytest.fixture
async def database(tmp_path):
    database = SQLiteDatabase(tmp_path / "本地 数据" / "companion.db")
    try:
        await database.open()
        yield database
    finally:
        await database.close()


async def test_open_applies_sqlite_connection_settings(database):
    assert database.path.is_file()

    async with database.db_session() as session:
        assert await session.scalar(text("SELECT 1")) == 1
        assert await session.scalar(text("PRAGMA foreign_keys")) == 1
        assert await session.scalar(text("PRAGMA journal_mode")) == "wal"
        assert await session.scalar(text("PRAGMA synchronous")) == 2
        assert await session.scalar(text("PRAGMA busy_timeout")) == 5000


async def test_waiting_writers_leave_connections_for_readers(database):
    """占住写事务时，四个等待写入的任务不能挤掉普通读者。"""
    async def write():
        async with database.transaction() as session:
            await session.execute(text("INSERT INTO samples VALUES (1)"))

    async with database.transaction() as session:
        await session.execute(text("CREATE TABLE samples (value INTEGER)"))
    async with asyncio.TaskGroup() as group:
        async with database.transaction() as session:
            await session.execute(text("INSERT INTO samples VALUES (1)"))
            for _ in range(4):
                group.create_task(write())
            await asyncio.sleep(0.05)
            async with asyncio.timeout(1), database.db_session() as reader:
                assert await reader.scalar(text("SELECT COUNT(*) FROM samples")) == 0
    async with database.db_session() as reader:
        assert await reader.scalar(text("SELECT COUNT(*) FROM samples")) == 5


async def test_new_session_reuses_returned_connection(database):
    async with database.db_session() as session:
        connection = await session.connection()
        first_connection = (await connection.get_raw_connection()).driver_connection

    async with database.db_session() as session:
        connection = await session.connection()
        assert (await connection.get_raw_connection()).driver_connection is first_connection


async def test_write_commits_and_failed_write_rolls_back(database):
    async with database.transaction() as session:
        await session.execute(text("CREATE TABLE samples (value INTEGER)"))
        await session.execute(text("INSERT INTO samples VALUES (1)"))

    with pytest.raises(ValueError, match="rollback probe"):
        async with database.transaction() as session:
            await session.execute(text("INSERT INTO samples VALUES (2)"))
            await session.execute(text("CREATE TABLE rolled_back (value INTEGER)"))
            raise ValueError("rollback probe")

    async with database.db_session() as session:
        assert list(await session.scalars(text("SELECT value FROM samples"))) == [1]
        assert await session.scalar(text(
            "SELECT name FROM sqlite_schema WHERE name = 'rolled_back'"
        )) is None


async def test_write_acquires_lock_on_first_access(database):
    async with database.transaction() as session:
        assert await session.scalar(text("SELECT 1")) == 1
        with closing(sqlite3.connect(database.path, timeout=0)) as competing_connection:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                competing_connection.execute("BEGIN IMMEDIATE")


async def test_close_rejects_new_session(database):
    await database.close()
    await database.close()

    with pytest.raises(RuntimeError, match="已关闭"):
        async with database.db_session():
            pytest.fail("已关闭的数据库不能创建会话。")


async def test_read_session_rejects_writes(database):
    async with database.transaction() as session:
        await session.execute(text("CREATE TABLE samples (value INTEGER)"))

    async with database.db_session() as session:
        assert await session.scalar(text("SELECT query_only FROM pragma_query_only")) == 1
        with pytest.raises(OperationalError, match="readonly"):
            await session.execute(text("INSERT INTO samples VALUES (1)"))

    # 连接归还后恢复可写：同一个池里的连接下次拿来写事务不会被挡。
    async with database.transaction() as session:
        await session.execute(text("INSERT INTO samples VALUES (1)"))
    async with database.db_session() as session:
        assert list(await session.scalars(text("SELECT value FROM samples"))) == [1]
