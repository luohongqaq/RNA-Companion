"""验证记忆任务的登记、领取、推进、失败收尾与重开。"""

from dataclasses import replace
from datetime import date, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from features.memory import migrate
from features.memory.domain.daily.progress import DailyJobProgress
from features.memory.domain.event.progress import EventJobProgress
from features.memory.domain.job import MemoryTask, MemoryTaskKind, StageCommitResult
from features.memory.domain.registration import MemoryChain, MemoryRegistration, RegistrationStatus
from features.memory.production.daily.output_parser import DailyOutputParser
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import MemoryJobRow
from infrastructure.sqlite import open_sqlite
from shared.errors import PermanentFailure, TemporaryFailure
from shared.jobs import JobFailure, Phase
from shared.time import BackendTime


from .test_daily_generation import output, request


def generated_daily(progress):
    """使用生成器测试的正常材料构造可恢复的日记候选。"""
    model_request = replace(request(), memory_date=progress.memory_date)
    model_request.payload["WINDOW_META"]["memory_date"] = progress.memory_date.isoformat()
    return replace(
        progress, candidate=DailyOutputParser.parse_daily(output(), model_request),
        review_source=model_request.review_source(),
    )


def registration(
    window_id: str = "w1",
    chain: MemoryChain = MemoryChain.DAILY,
    character_id: str = "c1",
    predecessor_window_id: str | None = None,
    source_order: int = 0,
) -> MemoryRegistration:
    """构造一条登记记录。"""
    return MemoryRegistration(
        window_id=window_id,
        chain=chain,
        character_id=character_id,
        predecessor_window_id=predecessor_window_id,
        source_order=source_order,
    )


def task(
    kind: MemoryTaskKind = MemoryTaskKind.CREATE_DAILY,
    *,
    stage: str = "generate",
    dedupe_key: str = "2026-01-01",
    target_key: str = "c1:2026-01-01",
    serial_key: str = "c1",
    priority: int = 0,
) -> MemoryTask:
    """构造一条待登记任务。"""
    return MemoryTask(
        kind=kind,
        stage=stage,
        dedupe_key=dedupe_key,
        target_key=target_key,
        serial_key=serial_key,
        priority=priority,
        progress=(
            EventJobProgress() if kind == MemoryTaskKind.EXTRACT_EVENTS
            else DailyJobProgress(date(2026, 1, 1))
        ),
    )


async def read_job(database, job_id: str) -> MemoryJobRow | None:
    """读一行任务。"""
    async with database.db_session() as session:
        return await session.get(MemoryJobRow, job_id)


async def force_due(database, job_id: str) -> None:
    """把任务的可用时间拨到现在，便于连续领取。"""
    async with database.transaction() as session:
        await session.execute(
            update(MemoryJobRow)
            .where(MemoryJobRow.job_id == job_id)
            .values(available_at=BackendTime.now())
        )


async def first_job_id(database) -> str:
    """取登记出来的第一条任务标识。"""
    async with database.db_session() as session:
        return await session.scalar(select(MemoryJobRow.job_id).limit(1))


async def test_registration_writes_job_and_marker(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)

        written = await store.register_window_tasks(registration(), [task()])
        registered = await store.read_registered_windows(MemoryChain.DAILY, ["w1", "w2"])

    assert written is RegistrationStatus.CREATED
    assert registered == {"w1"}


async def test_second_registration_writes_nothing(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])

        again = await store.register_window_tasks(
            registration(), [task(dedupe_key="2026-01-02", target_key="c1:2026-01-02")],
        )

    assert again is RegistrationStatus.EXISTS


async def test_registration_without_tasks_still_marks_window(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)

        written = await store.register_window_tasks(registration(), [])
        registered = await store.read_registered_windows(MemoryChain.DAILY, ["w1"])

    assert written is RegistrationStatus.CREATED
    assert registered == {"w1"}


async def test_mixed_scan_applies_queue_order_only_to_daily(tmp_path):
    """事件能独立入队，同日日记仍只放行队首，直接通知也不能插队。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        first, second = task(), task()
        event = MemoryTask.extract_events(window_id="w2", character_id="c1")
        await store.register_window_tasks(registration("w1"), [first])
        await store.register_window_tasks(registration("w2"), [second])
        await store.register_window_tasks(registration("w2", MemoryChain.EVENT), [event])
        kinds = frozenset({first.kind, event.kind})
        assert await store.scan_memory_jobs(frozenset(), 10) == []
        scanned = await store.scan_memory_jobs(kinds, 10)
        assert {job.job_id for job in scanned} == {first.job_id, event.job_id}
        assert await store.claim_memory_job(second.job_id, kinds) is None
        assert await store.claim_memory_job(first.job_id, kinds)
        assert await store.claim_memory_job(event.job_id, kinds)


async def test_scan_lists_ready_jobs_by_priority(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(
            registration("w1"),
            [task(priority=0, dedupe_key="a", target_key="t-a")],
        )
        await store.register_window_tasks(
            registration("w2"),
            [task(priority=5, dedupe_key="b", target_key="t-b")],
        )

        candidates = await store.scan_memory_jobs(frozenset({MemoryTaskKind.CREATE_DAILY}), 10)
        other = await store.scan_memory_jobs(frozenset({MemoryTaskKind.EXTRACT_EVENTS}), 10)

    assert [candidate.serial_key for candidate in candidates] == ["c1", "c1"]
    assert other == []


async def test_claim_increments_attempt_and_sets_lease(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])
        job_id = await first_job_id(database)

        claimed = await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))
        again = await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))
        row = await read_job(database, job_id)

    assert claimed is not None
    assert claimed.attempt == 1
    assert claimed.stage == "generate"
    assert again is None
    assert row.state == Phase.RUNNING.value
    assert row.lease_until is not None


async def test_not_due_job_cannot_be_claimed(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])
        job_id = await first_job_id(database)
        async with database.transaction() as session:
            await session.execute(
                update(MemoryJobRow)
                .where(MemoryJobRow.job_id == job_id)
                .values(available_at=BackendTime.now() + timedelta(minutes=5))
            )

        claimed = await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))

    assert claimed is None


async def test_event_extraction_is_exclusive_per_character(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(
            registration("w1", MemoryChain.EVENT),
            [task(
                MemoryTaskKind.EXTRACT_EVENTS, stage="generate",
                dedupe_key="2026-01-03", target_key="c1:2026-01-03",
            )],
        )
        await store.register_window_tasks(
            registration("w2", MemoryChain.EVENT),
            [task(
                MemoryTaskKind.EXTRACT_EVENTS, stage="generate",
                dedupe_key="2026-01-03", target_key="c1:2026-01-03",
            )],
        )
        await store.register_window_tasks(
            registration("w3", MemoryChain.DAILY),
            [task(priority=1, dedupe_key="w3", target_key="c1:2026-01-03")],
        )
        async with database.db_session() as session:
            event_ids = list(
                await session.scalars(
                    select(MemoryJobRow.job_id).where(
                        MemoryJobRow.job_type == MemoryTaskKind.EXTRACT_EVENTS.value
                    )
                )
            )
            daily_id = await session.scalar(
                select(MemoryJobRow.job_id).where(
                    MemoryJobRow.job_type == MemoryTaskKind.CREATE_DAILY.value
                )
            )

        first = await store.claim_memory_job(event_ids[0], frozenset(MemoryTaskKind))
        second = await store.claim_memory_job(event_ids[1], frozenset(MemoryTaskKind))
        daily = await store.claim_memory_job(daily_id, frozenset(MemoryTaskKind))

    assert first is not None
    assert second is None
    assert daily is not None


async def test_complete_stage_advances_and_keeps_data(tmp_path, monkeypatch):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])
        job_id = await first_job_id(database)
        claimed = await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))
        progress = generated_daily(claimed.progress)

        def unexpected_restore(*args):
            pytest.fail("提交阶段不应重复还原业务进度")

        with monkeypatch.context() as patch:
            patch.setattr(MemoryTaskKind, "restore_progress", unexpected_restore)
            advanced = await store.complete_memory_stage(job_id, 1, progress)
        stale = await store.complete_memory_stage(job_id, 9, claimed.progress)
        row = await read_job(database, job_id)

    assert advanced is StageCommitResult.COMMITTED
    assert stale is StageCommitResult.LEASE_LOST
    assert row.stage == "review"
    assert row.state == Phase.RUNNING.value
    assert row.result_json == {"schema_version": 1, "progress": progress.to_json(), "usage": []}
    assert progress.memory_date == date(2026, 1, 1)
    assert claimed.daily_progress.candidate is None
    assert MemoryTaskKind.CREATE_DAILY.restore_progress(row.result_json) == progress


async def test_daily_completion_rolls_back_if_job_cannot_finish(tmp_path):
    """模拟打勾后任务状态写入失败，确认正式日记与标记同步回滚。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task(stage="publish")])
        job_id = await first_job_id(database)
        claimed = await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))
        async with database.transaction() as session:
            await session.execute(text("""
                CREATE TRIGGER reject_done BEFORE UPDATE OF state ON memory_jobs
                WHEN NEW.state = 'done' BEGIN SELECT RAISE(ABORT, 'reject done'); END
            """))
        with pytest.raises(IntegrityError, match="reject done"):
            await store.complete_memory_stage(job_id, claimed.attempt, generated_daily(claimed.progress))
        row = await read_job(database, job_id)
        assert row.state == Phase.RUNNING and row.completed_by is None
        assert await store.read_published_daily("c1", claimed.daily_progress.memory_date) is None


async def test_last_stage_finishes_job(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(
            registration(), [task(stage="publish")],
        )
        job_id = await first_job_id(database)
        claimed = await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))

        done = await store.complete_memory_stage(job_id, 1, generated_daily(claimed.progress))
        row = await read_job(database, job_id)

    assert done is StageCommitResult.COMMITTED
    assert row.state == Phase.DONE.value
    assert row.finished_at is not None


async def test_failure_backs_off_and_stops_after_eight_retries(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])
        job_id = await first_job_id(database)

        delays = []
        will_retry = True
        for _ in range(9):
            claimed = await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))
            assert claimed is not None
            will_retry = await store.fail_memory_job(job_id, claimed.attempt, JobFailure.from_exception(TemporaryFailure("boom")))
            row = await read_job(database, job_id)
            if will_retry:
                delays.append(row.available_at - row.updated_at)
                await force_due(database, job_id)

    assert [delay.total_seconds() for delay in delays] == [5, 15, 60, 300, 900, 3600, 10800, 21600]
    assert row.failure_count == 9
    assert will_retry is False
    assert not JobFailure.from_json(row.failure_json).is_permanent
    assert row.state == Phase.FAILED.value


async def test_only_failed_jobs_can_reopen(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])
        job_id = await first_job_id(database)

        ready = await store.reopen_memory_job(job_id, "还没失败")
        await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))
        await store.fail_memory_job(job_id, 1, JobFailure.from_exception(PermanentFailure("boom")))
        reopened = await store.reopen_memory_job(job_id, "换了模型")
        row = await read_job(database, job_id)

    assert ready is False
    assert reopened is True
    assert row.state == Phase.READY.value
    assert row.failure_count == 0
    assert row.reopened_reason == "换了模型"
    assert row.reopened_at is not None
    assert row.stage == "generate"


async def test_usage_is_appended_once_per_call(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])
        job_id = await first_job_id(database)
        claimed = await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))
        usage = {"stage": "generate", "call_seq": 1, "model": "m", "input_tokens": 10}

        first = await store.append_memory_usage(job_id, 1, usage)
        second = await store.append_memory_usage(job_id, 1, usage)
        stale = await store.append_memory_usage(job_id, 9, usage)
        await store.complete_memory_stage(job_id, 1, generated_daily(claimed.progress))
        row = await read_job(database, job_id)

    assert first is True
    assert second is True
    assert stale is False
    assert row.result_json["usage"] == [{**usage, "attempt": 1}]
    assert row.result_json["progress"]["candidate"] is not None


async def test_expired_lease_returns_job_to_ready(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])
        job_id = await first_job_id(database)
        await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))
        async with database.transaction() as session:
            await session.execute(
                update(MemoryJobRow)
                .where(MemoryJobRow.job_id == job_id)
                .values(lease_until=BackendTime.now() - timedelta(seconds=1))
            )

        reclaimed = await store.reset_expired_memory_jobs()
        row = await read_job(database, job_id)

    assert reclaimed == 1
    assert row.state == Phase.READY.value
    assert row.lease_until is None
    assert row.stage == "generate"


async def test_interrupted_reset_preserves_failure_budget(tmp_path):
    """启动只收回执行中的任务，保留失败历史及原有退避进度。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await store.register_window_tasks(registration(), [task()])
        job_id = await first_job_id(database)
        kinds = frozenset(MemoryTaskKind)
        first = await store.claim_memory_job(job_id, kinds)
        failure = JobFailure.from_exception(TemporaryFailure("boom"))
        assert await store.fail_memory_job(job_id, first.attempt, failure)
        waiting = await read_job(database, job_id)
        assert await store.reset_interrupted_memory_jobs() == 0
        assert (await read_job(database, job_id)).available_at == waiting.available_at

        # 模拟退避到期，通过真实领取获得新代次，随后模拟执行中重启。
        async with database.transaction() as session:
            await session.execute(
                update(MemoryJobRow).where(MemoryJobRow.job_id == job_id)
                .values(available_at=BackendTime.now())
            )
        second = await store.claim_memory_job(job_id, kinds)
        assert await store.reset_interrupted_memory_jobs() == 1
        row = await read_job(database, job_id)
        assert row.state == Phase.READY.value and row.lease_until is None
        assert row.attempt == second.attempt == 2
        assert row.failure_count == 1
        assert row.failure_json == waiting.failure_json
        assert row.result_json == waiting.result_json and row.stage == waiting.stage

        current = await store.claim_memory_job(job_id, kinds)
        assert current.attempt == 3
        assert not await store.renew_memory_lease(job_id, second.attempt)
        assert await store.fail_memory_job(job_id, current.attempt, failure)
        assert (await read_job(database, job_id)).failure_count == 2


async def test_busy_target_does_not_create_registration(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        first = MemoryTask.extract_events(window_id="w1", character_id="c1", acquire_date=date(2026, 8, 12))
        second = MemoryTask.extract_events(window_id="w2", character_id="c1", acquire_date=date(2026, 8, 12))
        assert await store.register_window_tasks(
            registration("w1", MemoryChain.EVENT), [first],
        ) is RegistrationStatus.CREATED
        assert await store.register_window_tasks(
            registration("w1", MemoryChain.EVENT), [first],
        ) is RegistrationStatus.EXISTS
        assert await store.register_window_tasks(
            registration("w2", MemoryChain.EVENT), [second],
        ) is RegistrationStatus.CREATED
        assert await store.read_registered_windows(MemoryChain.EVENT, ("w1", "w2")) == {"w1", "w2"}


async def test_event_same_day_serial_cross_day_parallel(tmp_path):
    from contracts.conversation import SealedWindowFacts
    from features.memory.window_task_builder import EventTaskBuilder

    day1 = date(2026, 8, 12)
    day2 = date(2026, 8, 13)
    builder = EventTaskBuilder()
    t1 = BackendTime.now()
    t2 = t1 + timedelta(minutes=5)
    f1 = SealedWindowFacts(
        window_id="w1", conversation_id="conv1", character_id="c1",
        predecessor_window_id=None, sealed_at=t1, through_turn_seq=2,
        complete_count=2, turn_total=2, attribution_dates=(day1, day2),
    )
    f2 = SealedWindowFacts(
        window_id="w2", conversation_id="conv1", character_id="c1",
        predecessor_window_id="w1", sealed_at=t2, through_turn_seq=1,
        complete_count=1, turn_total=1, attribution_dates=(day1,),
    )
    async with open_sqlite(tmp_path / "event_queue.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        tasks1 = builder.build_tasks(f1)
        tasks2 = builder.build_tasks(f2)
        assert len(tasks1) == 2 and len(tasks2) == 1
        assert await store.register_window_tasks(builder.registration_for(f1), tasks1) is RegistrationStatus.CREATED
        assert await store.register_window_tasks(builder.registration_for(f2), tasks2) is RegistrationStatus.CREATED

        async with database.db_session() as session:
            assert (await session.get(MemoryJobRow, tasks1[0].job_id)).dedupe_key == day1.isoformat()
            assert (await session.get(MemoryJobRow, tasks1[1].job_id)).dedupe_key == day2.isoformat()
            assert (await session.get(MemoryJobRow, tasks2[0].job_id)).completed_by is None

        kinds = frozenset({MemoryTaskKind.EXTRACT_EVENTS})
        # w1 day1 先领，同日 w2 day1 不能并发领取，但 w1 day2 可以跨日并行领取。
        j1_day1 = await store.claim_memory_job(tasks1[0].job_id, kinds)
        assert j1_day1 is not None and j1_day1.event_progress.acquire_date == day1
        assert await store.claim_memory_job(tasks2[0].job_id, kinds) is None
        j1_day2 = await store.claim_memory_job(tasks1[1].job_id, kinds)
        assert j1_day2 is not None and j1_day2.event_progress.acquire_date == day2

        # w1 day1 失败退避后，同日 w2 day1 可以先尝试。
        await store.fail_memory_job(
            j1_day1.job_id, j1_day1.attempt, JobFailure.from_exception(TemporaryFailure("boom")),
        )
        j2_day1 = await store.claim_memory_job(tasks2[0].job_id, kinds)
        assert j2_day1 is not None and j2_day1.window_id == "w2"
