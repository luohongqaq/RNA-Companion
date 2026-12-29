"""验证结构化画像草稿升级时的重置范围。"""

from features.memory import MEMORY_SCHEMA, migrate
from features.memory.store.orm_models import MemoryJobRow
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite

from .test_job_model import job_values


async def test_only_unfinished_legacy_profile_drafts_restart(tmp_path):
    previous = ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:21])
    saved = {
        "schema_version": 1, "usage": [{"input_tokens": 123}],
        "progress": {"candidates": ["{}"], "has_candidates": True},
        "llm_call_progress": {"stage": "review"},
    }
    async with open_sqlite(tmp_path / "memory.db") as database:
        await SchemaMigrator(database).apply((previous,))
        async with database.transaction() as session:
            for state in ("ready", "failed", "done"):
                session.add(MemoryJobRow(**job_values(
                    job_id=state, window_id=state, job_type="extract_profile",
                    state=state, stage="review", result_json=saved,
                )))
        await migrate(database)
        async with database.db_session() as session:
            for state in ("ready", "failed"):
                row = await session.get(MemoryJobRow, state)
                assert (row.stage, row.state) == ("generate", state)
                assert row.result_json == {"schema_version": 1, "progress": {}, "usage": saved["usage"]}
            assert (await session.get(MemoryJobRow, "done")).result_json == saved
