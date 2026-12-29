"""验证任务进度的旧版恢复、惰性升级和未知版本保护。"""

import json
from dataclasses import FrozenInstanceError, replace
from datetime import date

import pytest

from features.memory import migrate
from features.memory.domain.daily.progress import DailyJobProgress
from features.memory.domain.event.progress import EventJobProgress
from features.memory.domain.job import MemoryTaskKind, StageCommitResult
from features.memory.domain.job_progress import JobProgressRecord
from features.memory.domain.topic.progress import TopicJobProgress
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import MemoryJobRow
from infrastructure.sqlite import open_sqlite
from shared.errors import StoredPayloadError
from shared.jobs import Phase

from .test_memory_store import first_job_id, generated_daily, read_job, registration, task


DAILY = MemoryTaskKind.CREATE_DAILY


@pytest.mark.parametrize(("kind", "progress"), [
    (DAILY, DailyJobProgress(date(2026, 1, 1))),
    (MemoryTaskKind.EXTRACT_EVENTS, EventJobProgress(cards=())),
    (MemoryTaskKind.CONSOLIDATE_TOPIC, TopicJobProgress(
        pending_card_ids=("a", "c"), delta_ids=("d1", "d2"), card_ids=("a", "c"),
    )),
    (MemoryTaskKind.CONSOLIDATE_TOPIC, TopicJobProgress(delta_ids=("d",), card_ids=("c",), assessed_delta_ids=("d",))),
])
def test_progress_round_trip(kind, progress):
    result = kind.store_progress(progress)
    assert set(result) == {"schema_version", "progress", "usage"}
    assert result["schema_version"] == 1
    assert kind.restore_progress(json.loads(json.dumps(result))) == progress


@pytest.mark.parametrize("version", [2, -1, True, None, "1", 1.0])
def test_unsupported_version_cannot_be_read_or_replaced(version):
    data = {"schema_version": version, "progress": {"memory_date": "2026-01-01"}}
    with pytest.raises(StoredPayloadError):
        DAILY.restore_progress(data)
    with pytest.raises(StoredPayloadError):
        DAILY.store_progress(DailyJobProgress(date(2026, 1, 1)), data)


@pytest.mark.parametrize("data", [
    {"progress": {}}, {"schema_version": 1}, {"schema_version": 1, "progress": []},
    {"usage": [False]}, {"usage": {}}, [], "bad",
])
def test_invalid_envelope_is_not_silently_reset(data):
    with pytest.raises(StoredPayloadError):
        JobProgressRecord.from_json(data)


def test_task_rejects_foreign_progress_and_missing_date():
    with pytest.raises(StoredPayloadError):
        DAILY.store_progress(EventJobProgress())
    with pytest.raises(StoredPayloadError):
        DAILY.restore_progress({"window_id": "w1"})


async def set_result(database, job_id, value):
    async with database.transaction() as session:
        row = await session.get(MemoryJobRow, job_id)
        row.result_json = value


@pytest.mark.parametrize("append_first", [False, True])
async def test_flat_legacy_progress_upgrades_on_next_write(tmp_path, append_first):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])
        job_id = await first_job_id(database)
        usage = [{"attempt": 0, "stage": "generate", "call_seq": 1}]
        old = {"memory_date": "2026-01-01", "window_id": "w1", "usage": usage}
        await set_result(database, job_id, old)
        job = await store.claim_memory_job(job_id, frozenset({DAILY}))
        assert job.daily_progress.memory_date == date(2026, 1, 1)
        assert (await read_job(database, job_id)).result_json == old
        if append_first:
            await store.append_memory_usage(job_id, job.attempt, {"stage": "generate", "call_seq": 2})
            usage = [*usage, {"attempt": 1, "stage": "generate", "call_seq": 2}]
            upgraded = (await read_job(database, job_id)).result_json
            assert upgraded["schema_version"] == 1
            assert DAILY.restore_progress(upgraded) == job.progress
        updated = generated_daily(job.daily_progress)
        result = await store.complete_memory_stage(job_id, job.attempt, updated)
        assert result is StageCommitResult.COMMITTED
        row = await read_job(database, job_id)
        assert row.stage == "review"
        assert row.result_json == {"schema_version": 1, "progress": updated.to_json(), "usage": usage}
        assert "window_id" not in row.result_json["progress"]
        assert DAILY.restore_progress(row.result_json) == updated


def test_frozen_progress_is_replaced_without_changing_the_original():
    before = DailyJobProgress(date(2026, 1, 1))
    with pytest.raises(FrozenInstanceError):
        before.memory_date = date(2026, 1, 2)
    after = replace(before, memory_date=date(2026, 1, 2))
    assert before.memory_date == date(2026, 1, 1)
    assert after.memory_date == date(2026, 1, 2)
    assert not hasattr(after, "extra")


@pytest.mark.parametrize("kind", list(MemoryTaskKind))
def test_unrecognized_fields_are_not_preserved(kind):
    data = {"schema_version": 1, "progress": {"canddiate": True}, "usage": []}
    with pytest.raises(StoredPayloadError, match="未知字段"):
        kind.restore_progress(data)


def test_previous_upgrade_kept_redundant_window_id():
    data = {"schema_version": 1, "progress": {"window_id": "w1", "cards": []}}
    progress = MemoryTaskKind.EXTRACT_EVENTS.restore_progress(data)
    assert progress.to_json() == {"cards": []}
    assert data["progress"]["window_id"] == "w1"


@pytest.mark.parametrize("unknown_field", [False, True])
async def test_invalid_result_leaves_job_and_usage_untouched(tmp_path, unknown_field):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])
        job_id = await first_job_id(database)
        original = (await read_job(database, job_id)).result_json
        future = {**original, "schema_version": 2}
        if unknown_field:
            future = {**original, "progress": {**original["progress"], "canddiate": "错误字段"}}
        await set_result(database, job_id, future)
        with pytest.raises(StoredPayloadError):
            await store.claim_memory_job(job_id, frozenset({DAILY}))
        row = await read_job(database, job_id)
        assert row.state == Phase.READY and row.attempt == 0
        assert row.result_json == future
        await set_result(database, job_id, original)
        job = await store.claim_memory_job(job_id, frozenset({DAILY}))
        await set_result(database, job_id, future)
        with pytest.raises(StoredPayloadError):
            await store.append_memory_usage(job_id, job.attempt, {"stage": "generate", "call_seq": 1})
        with pytest.raises(StoredPayloadError):
            await store.complete_memory_stage(job_id, job.attempt, job.progress)
        row = await read_job(database, job_id)
        assert row.stage == "generate"
        assert row.result_json == future
