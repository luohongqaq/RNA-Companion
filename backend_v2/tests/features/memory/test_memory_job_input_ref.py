"""验证移除前情引用时保留旧库登记记录。"""

import pytest
from sqlalchemy import text

from features.memory import MEMORY_SCHEMA, migrate
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite


@pytest.mark.parametrize("version", [3, 7])
async def test_upgrade_removes_only_obsolete_input_refs(tmp_path, version):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((
            ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:version]),
        ))
        table, digest = (
            ("memory_context_refs", "selection_hash") if version == 3
            else ("memory_job_input_refs", "input_hash")
        )
        async with database.transaction() as session:
            await session.execute(text(
                f"INSERT INTO {table} (window_id, {digest}, format_version, created_at) "
                "VALUES ('w1', 'hash', 1, '2026-01-01')"
            ))
            await session.execute(text(
                "INSERT INTO memory_registrations (window_id, chain, character_id, registered_at) "
                "VALUES ('w1', 'event', 'c1', '2026-01-01')"
            ))
        await migrate(database)
        await migrate(database)
        async with database.db_session() as session:
            names = set(await session.scalars(text("SELECT name FROM sqlite_schema WHERE type='table'")))
            assert not names.intersection({"memory_context_refs", "memory_job_input_refs"})
            assert await session.scalar(text("SELECT window_id FROM memory_registrations")) == "w1"
