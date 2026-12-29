"""验证旧日记任务迁移后的进度保留和发布恢复。"""

from datetime import date, timedelta

import pytest
from sqlalchemy import text

from features.memory import MEMORY_SCHEMA, migrate
from features.memory.domain.daily.progress import DailyJobProgress
from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.job import MemoryTaskKind
from features.memory.memory_processing import MemoryJobExecutor
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import MemoryJobRow
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite
from shared.jobs import Phase
from shared.time import BackendTime

from .test_generators import multi_window_generator, register_daily_window
from .test_job_model import job_values


@pytest.mark.parametrize("stage", ["write", "confirm", "activate"])
async def test_v12_resumes_approved_daily_without_model_calls(tmp_path, stage):
    """旧发布恢复点保留审核候选和模型用量，重新领取后直接发布。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:11]),))
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        kinds = frozenset({MemoryTaskKind.CREATE_DAILY})
        job = await store.claim_memory_job(key, kinds)
        generator = multi_window_generator(store)
        progress = await generator.generate(MemoryJobExecutionContext(job))
        async with database.transaction() as session:
            row = await session.get(MemoryJobRow, key)
            saved = job.kind.store_progress(progress, row.result_json)
            row.result_json = saved
            row.stage, row.state, row.lease_until = stage, Phase.READY, None

        await migrate(database)
        resumed = await store.claim_memory_job(key, kinds)
        assert resumed.stage == "publish" and resumed.daily_progress == progress
        generator.writer.write.reset_mock()
        await MemoryJobExecutor(store, {job.kind: generator}).execute(resumed)
        generator.writer.write.assert_not_awaited()
        generator.review_writer.write.assert_not_awaited()
        assert (await store.read_published_daily("c1", progress.memory_date)).document == progress.candidate
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, key)
            assert (row.state, row.completed_by, row.result_json) == (Phase.DONE, key, saved)


async def test_v12_changes_only_pending_daily_publication_stages(tmp_path):
    """迁移不重开失败任务、不清租约，也不改变其他记忆类型和历史终态。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:11]),))
        cases = [
            (MemoryTaskKind.CREATE_DAILY, "confirm", Phase.FAILED, "publish"),
            (MemoryTaskKind.CREATE_DAILY, "activate", Phase.RUNNING, "publish"),
            (MemoryTaskKind.CREATE_DAILY, "activate", Phase.DONE, "activate"),
            (MemoryTaskKind.CREATE_DAILY, "review", Phase.READY, "review"),
            (MemoryTaskKind.EXTRACT_EVENTS, "activate", Phase.READY, "activate"),
            (MemoryTaskKind.CONSOLIDATE_TOPIC, "generate", Phase.READY, "generate"),
        ]
        deadline = BackendTime.now() + timedelta(minutes=1)
        async with database.transaction() as session:
            for index, (kind, stage, state, _) in enumerate(cases):
                session.add(MemoryJobRow(**job_values(
                    job_id=str(index), window_id=f"w{index}", job_type=kind, stage=stage, state=state,
                    attempt=2, lease_until=deadline if state == Phase.RUNNING else None,
                )))
        # 只验证 V11 → V12。V17 会另行把未发布的事件任务退回索引阶段。
        await SchemaMigrator(database).apply((ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:12]),))
        async with database.db_session() as session:
            for index, (_, _, state, expected) in enumerate(cases):
                row = await session.get(MemoryJobRow, str(index))
                assert (row.stage, row.state, row.attempt) == (expected, state, 2)
                if state == Phase.RUNNING:
                    assert row.lease_until == deadline


@pytest.mark.parametrize("legacy", [
    {"schema_version": 1, "progress": {"regeneration_reason": "截断"}},
    {"regenerated": True},
])
async def test_v11_resets_only_legacy_rework(tmp_path, legacy):
    """旧返工从生成恢复，正常修改中的任务和已发布数据保持原样。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:10]),))
        usage = [{"stage": "review", "input_tokens": 100}]
        old = {**legacy, "usage": usage}
        current = {"schema_version": 1, "progress": {"review_summary": "截断", "revision_count": 1}}
        async with database.transaction() as session:
            session.add(MemoryJobRow(**job_values(stage="review", result_json=old, attempt=2)))
            session.add(MemoryJobRow(**job_values(
                job_id="current", window_id="w2", stage="revise", result_json=current,
            )))
            session.add(MemoryJobRow(**job_values(
                job_id="done", window_id="w3", stage="activate", state=Phase.DONE, result_json=old,
            )))
        await migrate(database)
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, "job-1")
            assert (row.stage, row.attempt) == ("generate", 2)
            assert row.result_json == {
                "schema_version": 1, "progress": {"memory_date": "2026-01-01"}, "usage": usage,
            }
            unchanged = await session.get(MemoryJobRow, "current")
            assert (unchanged.stage, unchanged.result_json) == ("revise", current)
            assert (await session.get(MemoryJobRow, "done")).result_json == old


async def create_v9(database):
    await SchemaMigrator(database).apply((
        ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:9]),
    ))


@pytest.mark.parametrize("state", [Phase.READY, Phase.RUNNING, Phase.FAILED])
async def test_v10_resets_progress_without_claiming_or_reopening(tmp_path, state):
    """迁移保留退避、代次、失败和用量，回收或重开后走正常领取流程。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await create_v9(database)
        now = BackendTime.now()
        due = now + timedelta(hours=1)
        lease = due if state == Phase.RUNNING else None
        usage = [{"stage": "generate", "input_tokens": 2000, "output_tokens": 500}]
        old = {"candidate": {"old_title": "旧候选"}, "review_source": {"old": True}}
        result = {"schema_version": 1, "progress": old, "usage": usage}
        if state == Phase.FAILED:
            result = {**old, "usage": usage}
        async with database.transaction() as session:
            session.add(MemoryJobRow(**job_values(
                stage="review", state=state, result_json=result, attempt=3,
                failure_count=2, failure_json={"reason": "历史失败"},
                available_at=due, lease_until=lease,
            )))

        await migrate(database)
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, "job-1")
            assert (row.stage, row.state, row.attempt) == ("generate", state, 3)
            assert (row.available_at, row.lease_until) == (due, lease)
            assert row.failure_count == 2 and row.failure_json == {"reason": "历史失败"}
            assert row.result_json == {
                "schema_version": 1, "progress": {"memory_date": "2026-01-01"}, "usage": usage,
            }

        store = SQLiteMemoryStore(database)
        kinds = frozenset({MemoryTaskKind.CREATE_DAILY})
        assert await store.claim_memory_job("job-1", kinds) is None
        if state == Phase.RUNNING:
            assert await store.reset_interrupted_memory_jobs() == 1
        elif state == Phase.FAILED:
            assert await store.reopen_memory_job("job-1", "人工确认")
        else:
            async with database.transaction() as session:
                row = await session.get(MemoryJobRow, "job-1")
                row.available_at = now
        job = await store.claim_memory_job("job-1", kinds)
        assert job.stage == "generate" and job.attempt == 4
        assert job.progress == DailyJobProgress(date(2026, 1, 1))


async def test_v10_skips_protected_rows_and_runs_only_once(tmp_path):
    """保留终态、补写、其他任务、未知版本和异常记录，再次启动不清空新进度。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await create_v9(database)
        old = {"schema_version": 1, "progress": {"candidate": {"title": "保留"}}}
        cases = {
            "done": {"state": "done"},
            "obsolete": {"state": "obsolete"},
            "covered": {"completed_by": "done"},
            "event": {"job_type": "extract_events"},
            "future": {"result_json": {"schema_version": 2, "progress": {}}},
            "invalid_usage": {"result_json": {"usage": "异常"}},
        }
        async with database.transaction() as session:
            for key, overrides in cases.items():
                values = job_values(job_id=key, window_id=key, stage="review", result_json=old)
                session.add(MemoryJobRow(**(values | overrides)))
            session.add(MemoryJobRow(**job_values(stage="review")))
            session.add(MemoryJobRow(**job_values(job_id="bad", window_id="bad", stage="review")))
            await session.flush()
            await session.execute(text("UPDATE memory_jobs SET result_json = '{' WHERE job_id = 'bad'"))

        await migrate(database)
        async with database.transaction() as session:
            for key, overrides in cases.items():
                row = await session.get(MemoryJobRow, key)
                assert row.stage == "review" and row.result_json == overrides.get("result_json", old)
            assert await session.scalar(text("SELECT result_json FROM memory_jobs WHERE job_id = 'bad'")) == "{"
            row = await session.get(MemoryJobRow, "job-1")
            assert row.stage == "generate" and row.result_json["usage"] == []
            row.stage, row.result_json = "review", old
        await migrate(database)
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, "job-1")
            assert row.stage == "review" and row.result_json == old
