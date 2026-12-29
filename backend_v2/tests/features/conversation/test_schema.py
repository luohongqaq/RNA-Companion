"""验证 conversation 的表结构、两条唯一约束和版本升级。"""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from features.conversation import CONVERSATION_SCHEMA
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite


async def test_a_character_has_one_open_conversation_at_a_time(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with database.transaction() as session:
            await session.execute(text(
                "INSERT INTO conversations (conversation_id, character_id, created_at)"
                " VALUES ('c1', 'char-1', 't')"
            ))
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                await session.execute(text(
                    "INSERT INTO conversations (conversation_id, character_id, created_at)"
                    " VALUES ('c2', 'char-1', 't')"
                ))

        # 归档之后同一个角色才能开新对话，并记下它接着哪一条。
        async with database.transaction() as session:
            await session.execute(text(
                "UPDATE conversations SET sealed_at = 't' WHERE conversation_id = 'c1'"
            ))
            await session.execute(text(
                "INSERT INTO conversations"
                " (conversation_id, character_id, created_at, predecessor_conversation_id)"
                " VALUES ('c2', 'char-1', 't', 'c1')"
            ))
        async with database.db_session() as session:
            assert (await session.execute(text(
                "SELECT conversation_id, sealed_at, predecessor_conversation_id"
                " FROM conversations ORDER BY conversation_id"
            ))).all() == [("c1", "t", None), ("c2", None, "c1")]


async def test_old_chat_module_is_adopted_and_its_events_table_renamed(tmp_path):
    # 老库：台账记在 chat 名下，事件表还叫 chat_events。第 5 版要把两样都追上来，
    # 而不是把它当成一个全新的模块从第 1 版重建。
    legacy = ModuleSchema(name="chat", versions=CONVERSATION_SCHEMA.versions[:4])

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((legacy,))
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with database.db_session() as session:
            tables = [
                row[0] for row in await session.execute(
                    text("SELECT name FROM sqlite_master WHERE type = 'table'")
                )
            ]
            indexes = [
                row[0] for row in await session.execute(
                    text("SELECT name FROM sqlite_master WHERE type = 'index'")
                )
            ]
            ledgers = [
                tuple(row) for row in await session.execute(
                    text("SELECT module, version FROM schema_versions")
                )
            ]

    assert "conversation_events" in tables
    assert "chat_events" not in tables
    assert "ix_conversation_events_conversation" in indexes
    assert "ix_chat_events_conversation" not in indexes
    assert ledgers == [("conversation", CONVERSATION_SCHEMA.latest)]


async def test_conversation_has_only_one_current_window(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with database.transaction() as session:
            await session.execute(text(
                "INSERT INTO conversations (conversation_id, character_id, created_at)"
                " VALUES ('c1', 'char-1', 't')"
            ))
            await session.execute(
                text(
                    "INSERT INTO windows (window_id, conversation_id, window_seq, status, created_at, sealed_at)"
                    " VALUES ('s1', 'c1', 1, 'current', 't', NULL)"
                )
            )

        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                await session.execute(
                    text(
                        "INSERT INTO windows (window_id, conversation_id, window_seq, status, created_at, sealed_at)"
                        " VALUES ('s2', 'c1', 2, 'current', 't', NULL)"
                    )
                )

        # 封存过的窗口可以有多个：唯一索引只约束 open 那一行。
        async with database.transaction() as session:
            await session.execute(
                text(
                    "INSERT INTO windows (window_id, conversation_id, window_seq, status, created_at, sealed_at)"
                    " VALUES ('s3', 'c1', 2, 'sealed', 't', 't')"
                )
            )


async def test_upgrade_keeps_the_conversation_and_its_windows(tmp_path):
    # 第 19 版重建了 conversations（去掉列上的唯一约束）。旧库里的对话和窗口要原样留下，
    # 引用它的表也不能被这次重建改坏。
    before_rebuild = ModuleSchema(name="conversation", versions=CONVERSATION_SCHEMA.versions[:18])
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((before_rebuild,))
        async with database.transaction() as session:
            await session.execute(text(
                "INSERT INTO conversations (conversation_id, character_id, created_at)"
                " VALUES ('c1', 'char-1', 't')"
            ))
            await session.execute(text(
                "INSERT INTO sessions (session_id, conversation_id, session_seq, status, created_at)"
                " VALUES ('s1', 'c1', 1, 'current', 't')"
            ))

        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))

        async with database.db_session() as session:
            assert (await session.execute(text(
                "SELECT conversation_id, sealed_at, predecessor_conversation_id FROM conversations"
            ))).all() == [("c1", None, None)]
            assert (await session.execute(text(
                "SELECT window_id, conversation_id FROM windows"
            ))).all() == [("s1", "c1")]
            assert (await session.execute(text("PRAGMA foreign_key_check"))).all() == []
            indexes = [
                row[0] for row in await session.execute(
                    text("SELECT name FROM sqlite_master WHERE type = 'index'")
                )
            ]
            assert "ux_conversations_open" in indexes