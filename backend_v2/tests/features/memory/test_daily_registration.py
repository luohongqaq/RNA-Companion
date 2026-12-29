"""验证日记登记：按归属日拆任务、同一目标串行和异常窗口隔离。"""

import asyncio
from unittest.mock import AsyncMock, Mock
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from contracts.conversation import SealedWindowFacts, WindowSealedEvent
from features.memory import MemoryConfig, build_memory_runtime, migrate
from features.memory.domain.job import MemoryTask, MemoryTaskKind
from features.memory.domain.registration import MemoryChain, RegistrationStatus
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory import MemoryProductionService
from features.memory.window_task_builder import DailyTaskBuilder
from features.memory.store.orm_models import MemoryJobRow
from infrastructure.sqlite import open_sqlite
from shared.errors import InvalidStateError
from shared.jobs import Phase
from shared.time import BackendTime


def facts(
    window_id: str = "w1",
    dates: tuple[date, ...] = (date(2026, 1, 1),),
    *,
    character_id: str = "character-1",
    complete: int = 2,
) -> SealedWindowFacts:
    """构造一个统计自洽的封存窗口。"""
    return SealedWindowFacts(
        window_id=window_id,
        conversation_id="conv",
        character_id=character_id,
        predecessor_window_id=None,
        sealed_at=datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
        through_turn_seq=complete,
        complete_count=complete,
        turn_total=complete,
        attribution_dates=tuple(dates),
    )


def daily_task(target: SealedWindowFacts) -> MemoryTask:
    """按窗口事实造一条日记任务。"""
    return MemoryTask.create_daily(
        window_id=target.window_id,
        character_id=target.character_id,
        memory_date=target.attribution_dates[0],
    )


def orphan_job(now: datetime) -> MemoryJobRow:
    """造一条没有登记行的日记任务，模拟绕过登记事务直接写库的行。"""
    gone = facts("gone")
    return MemoryJobRow.schedule(
        DailyTaskBuilder().registration_for(gone), daily_task(gone), now,
    )


async def read_jobs(database) -> list[MemoryJobRow]:
    """按登记顺序读出任务表。"""
    async with database.db_session() as session:
        rows = await session.execute(select(MemoryJobRow).order_by(MemoryJobRow.created_at))
        return list(rows.scalars())


async def test_each_attribution_date_becomes_one_task():
    tasks = DailyTaskBuilder().build_tasks(facts(dates=(date(2026, 1, 1), date(2026, 1, 2))))

    assert [task.kind for task in tasks] == [MemoryTaskKind.CREATE_DAILY] * 2
    assert [task.dedupe_key for task in tasks] == ["2026-01-01", "2026-01-02"]
    assert [task.target_key for task in tasks] == [
        "character-1:2026-01-01", "character-1:2026-01-02",
    ]
    assert {task.stage for task in tasks} == {"generate"}
    assert all(task.serial_key == task.target_key for task in tasks)
    assert tasks[0].progress.memory_date == date(2026, 1, 1)


async def test_a_window_with_turns_but_no_dates_is_rejected():
    with pytest.raises(InvalidStateError):
        DailyTaskBuilder().build_tasks(facts(dates=(), complete=2))


async def test_zero_turns_cannot_mark_a_window_registered():
    with pytest.raises(InvalidStateError):
        DailyTaskBuilder().build_tasks(facts(dates=(), complete=0))


async def test_registration_writes_one_job_per_date(tmp_path):
    target = facts(dates=(date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)), complete=3)
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())

        written = await service.register_window(
            target, DailyTaskBuilder(),
        )
        jobs = await read_jobs(database)

    assert written is RegistrationStatus.CREATED
    assert [job.dedupe_key for job in jobs] == ["2026-01-01", "2026-01-02", "2026-01-03"]


async def test_same_day_queues_by_seal_time_without_blocking_another_day(tmp_path):
    earlier = facts("z")
    later = replace(facts("a", (date(2026, 1, 1), date(2026, 1, 2))),
                    sealed_at=earlier.sealed_at + timedelta(microseconds=1))
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())
        for window in (later, earlier):
            assert await service.register_window(window, DailyTaskBuilder()) is RegistrationStatus.CREATED
        jobs = {(j.window_id, j.dedupe_key): j.job_id for j in await read_jobs(database)}
        first = jobs["z", "2026-01-01"]
        second = jobs["a", "2026-01-01"]
        independent = jobs["a", "2026-01-02"]
        assert len(jobs) == 3
        scanned = await store.scan_memory_jobs(frozenset({MemoryTaskKind.CREATE_DAILY}), 10)
        assert {job.job_id for job in scanned} == {first, independent}
        assert await store.claim_memory_job(second, frozenset(MemoryTaskKind)) is None
        # 模拟主动通知与扫描同时派发队首，另一天仍可独立领取。
        claims = await asyncio.gather(*(
            store.claim_memory_job(job_id, frozenset(MemoryTaskKind))
            for job_id in (first, first, second, independent)
        ))
        assert sum(job is not None for job in claims[:2]) == 1
        assert claims[2] is None
        assert claims[3] is not None and claims[3].job_id == independent
        assert await store.claim_memory_job(second, frozenset(MemoryTaskKind)) is None
        async with database.transaction() as session:
            await session.execute(update(MemoryJobRow).where(MemoryJobRow.job_id == first)
                                  .values(state=Phase.DONE.value))
        assert await store.claim_memory_job(second, frozenset(MemoryTaskKind))


async def test_daily_loop_only_registers_valid_windows_once(tmp_path):
    rescanned = asyncio.Event()
    calls = 0

    async def windows(limit):
        nonlocal calls
        calls += 1
        if calls == 2:
            rescanned.set()
        if calls > 1:
            return ()
        return tuple(map(WindowSealedEvent, (facts("bad", complete=0), facts("missing", dates=()), facts("good"))))

    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with build_memory_runtime(database=database, list_pending_events=windows,
                                 base_url="https://example.invalid", api_key=SecretStr("test"),
                                 read_window=AsyncMock(), read_profile=AsyncMock(), read_predecessor=AsyncMock(),
                                 ensure_event=AsyncMock(), defer_event=AsyncMock(),
                                 config=MemoryConfig(_env_file=None)) as (_, runtime):
            async with runtime.registration_polling_worker():
                async with asyncio.timeout(3):
                    while not await read_jobs(database):
                        await asyncio.sleep(0.01)
            async with runtime.registration_polling_worker():
                await asyncio.wait_for(rescanned.wait(), timeout=3)
        store = SQLiteMemoryStore(database)
        assert await store.read_registered_windows(MemoryChain.DAILY, ("bad", "missing", "good")) == {"good"}
        assert await store.read_registered_windows(MemoryChain.PROFILE, ("bad", "missing", "good")) == {"good"}
        jobs = await read_jobs(database)
        assert {job.job_type for job in jobs} == {MemoryTaskKind.CREATE_DAILY, MemoryTaskKind.EXTRACT_PROFILE}
        assert all(job.state == Phase.READY for job in jobs)


async def test_a_repeated_dedupe_key_fails_instead_of_deferring(tmp_path):
    target = facts()
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)

        # 同一天排两条说明登记出了问题：报错让这一窗计入失败，不要静默当成"已登记"。
        with pytest.raises(IntegrityError):
            await store.register_window_tasks(
                DailyTaskBuilder().registration_for(target), [daily_task(target), daily_task(target)],
            )
        registered = await store.read_registered_windows(MemoryChain.DAILY, ("w1",))
        jobs = await read_jobs(database)

    assert registered == set()
    assert jobs == []


async def test_backoff_allows_the_next_window_but_running_still_blocks(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())
        for window in (facts("b"), facts("a"), facts("c", character_id="other")):
            assert await service.register_window(window, DailyTaskBuilder()) is RegistrationStatus.CREATED
        jobs = {job.window_id: job.job_id for job in await read_jobs(database)}
        async with database.transaction() as session:
            await session.execute(
                update(MemoryJobRow).where(MemoryJobRow.job_id == jobs["a"])
                .values(available_at=BackendTime.now() + timedelta(days=1))
            )
        candidates = await store.scan_memory_jobs(frozenset({MemoryTaskKind.CREATE_DAILY}), 10)
        assert {c.job_id for c in candidates} == {jobs["b"], jobs["c"]}
        claimed = await store.claim_memory_job(jobs["b"], frozenset(MemoryTaskKind))
        assert await store.read_pending_daily_windows(claimed.job_id) == ("a", "b")
        async with database.transaction() as session:
            await session.execute(update(MemoryJobRow).where(MemoryJobRow.job_id == jobs["a"])
                                  .values(available_at=BackendTime.now()))
        assert await store.claim_memory_job(jobs["a"], frozenset(MemoryTaskKind)) is None
        assert await store.claim_memory_job(jobs["c"], frozenset(MemoryTaskKind)) is not None


async def test_a_job_without_a_registration_row_queues_by_creation_time(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())
        assert await service.register_window(facts("w1"), DailyTaskBuilder()) is RegistrationStatus.CREATED
        head_id = (await read_jobs(database))[0].job_id
        async with database.transaction() as session:
            orphan = orphan_job(BackendTime.now())
            session.add(orphan)
            orphan_id = orphan.job_id

        scanned = await store.scan_memory_jobs(frozenset({MemoryTaskKind.CREATE_DAILY}), 10)
        deferred = await store.claim_memory_job(orphan_id, frozenset(MemoryTaskKind))
        async with database.transaction() as session:
            await session.execute(
                update(MemoryJobRow).where(MemoryJobRow.job_id == head_id)
                .values(state=Phase.DONE.value)
            )
        scanned_after = await store.scan_memory_jobs(frozenset({MemoryTaskKind.CREATE_DAILY}), 10)
        claimed = await store.claim_memory_job(orphan_id, frozenset(MemoryTaskKind))

    # 缺登记行的任务按创建时间排队：有封存时间的先跑，它不插队；前一条结束后能领到。
    assert [c.job_id for c in scanned] == [head_id]
    assert deferred is None
    assert [c.job_id for c in scanned_after] == [orphan_id]
    assert claimed is not None and claimed.job_id == orphan_id


async def test_window_sealed_while_disabled_is_consumed_once_on_startup(tmp_path):
    from features.conversation import build_conversation_services
    from features.conversation.conversation_store_sqlite import SQLiteConversationStore
    from tests.features.conversation.test_seal import conversation_with_turns, migrate as setup_conversation

    path = tmp_path / "db"
    async with open_sqlite(path) as database:
        await setup_conversation(database)
        await migrate(database)
        _, window_id = await conversation_with_turns(database)
        await SQLiteConversationStore(database).switch_window(
            window_id, summary_through_turn_seq=2, window_tokens=10000,
        )
        event, = await build_conversation_services(database).window_events.list_pending_events(32)
        assert event.event_id == window_id

    async with open_sqlite(path) as database:
        services = build_conversation_services(database)
        events = services.window_events
        async with build_memory_runtime(
            base_url="https://example.invalid", api_key=SecretStr("test"),
            read_window=services.context.read_sealed_window_source,
            read_profile=AsyncMock(), read_predecessor=AsyncMock(return_value=None),
            database=database, config=MemoryConfig(_env_file=None),
            list_pending_events=events.list_pending_events,
            ensure_event=events.ensure_event, defer_event=events.defer_event,
        ) as (_, runtime):
            async with runtime.registration_polling_worker():
                async with asyncio.timeout(3):
                    while await events.list_pending_events(32):
                        await asyncio.sleep(0.01)
            store = SQLiteMemoryStore(database)
            kinds = frozenset({MemoryTaskKind.CREATE_DAILY})
            candidates = await store.scan_memory_jobs(kinds, 1)
            job = await store.claim_memory_job(candidates[0].job_id, kinds)
            daily_input = await runtime.input_processor.prepare_daily(job)
            assert daily_input.window_context.current_turns
            assert daily_input.base is None
        jobs = await read_jobs(database)
        assert jobs and all(row.window_id == window_id for row in jobs)
        daily_jobs = [row for row in jobs if row.job_type == MemoryTaskKind.CREATE_DAILY]
        profile_jobs = [row for row in jobs if row.job_type == MemoryTaskKind.EXTRACT_PROFILE]
        assert len(daily_jobs) == len(event.facts.attribution_dates)
        assert len(profile_jobs) == 1


async def test_notify_each_committed_daily_even_if_queue_full(tmp_path):
    """队列满不影响事件确认，重投和解绑后都不再通知旧派发器。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        event = WindowSealedEvent(facts(dates=(date(2026, 1, 1), date(2026, 1, 2))))
        ensure, defer = AsyncMock(), AsyncMock()
        service = MemoryProductionService(
            SQLiteMemoryStore(database), AsyncMock(return_value=(event,)), ensure, defer,
        )
        daily, other = Mock(return_value=False), Mock()
        builder = DailyTaskBuilder()
        with service.bind_dispatcher(frozenset({MemoryTaskKind.CREATE_DAILY}), daily):
            with pytest.raises(InvalidStateError):
                with service.bind_dispatcher(frozenset({MemoryTaskKind.EXTRACT_EVENTS}), other):
                    pass
            await service.register_pending_windows((builder,))
            ensure.assert_awaited_once_with(event.event_id)
            defer.assert_not_awaited()
            rows = await read_jobs(database)
            assert await service.register_window(event.facts, builder) is RegistrationStatus.EXISTS
        with service.bind_dispatcher(frozenset({MemoryTaskKind.EXTRACT_EVENTS}), other):
            await service.register_window(facts("w2"), builder)

    other.assert_not_called()
    sent = [call.args[0] for call in daily.call_args_list]
    assert len(sent) == len(rows) == 2
    assert {(c.job_id, c.serial_key) for c in sent} == {(r.job_id, r.serial_key) for r in rows}
