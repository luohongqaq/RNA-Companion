"""验证封存窗口的登记扫描：确认、重复交付、单窗隔离与退避。"""

from datetime import date, datetime, timezone

from unittest.mock import AsyncMock

from sqlalchemy import func, select

from features.memory import MemoryProductionService, migrate
from features.memory.window_task_builder import DailyTaskBuilder, WindowTaskBuilder
from features.memory.domain.registration import MemoryChain, RegistrationStatus
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import MemoryJobRow
from infrastructure.sqlite import open_sqlite
from contracts.conversation import SealedWindowFacts, WindowSealedEvent


def facts(window_id: str, *, day: int = 1, predecessor: str | None = None) -> SealedWindowFacts:
    """构造一个已封存窗口的登记事实。"""
    return SealedWindowFacts(
        window_id=window_id,
        conversation_id="c1",
        character_id="char",
        predecessor_window_id=predecessor,
        sealed_at=datetime(2026, 1, day, tzinfo=timezone.utc),
        through_turn_seq=2,
        complete_count=2,
        turn_total=2,
        attribution_dates=(date(2026, 1, day),),
    )


class EmptyTopicBuilder(WindowTaskBuilder):
    chain = MemoryChain.TOPIC

    def build_tasks(self, facts):
        return ()


def delivery(store, *items):
    events = tuple(WindowSealedEvent(item) for item in items)
    pending = AsyncMock(side_effect=[events, ()])
    return MemoryProductionService(store, pending, AsyncMock(), AsyncMock())


async def count_jobs(database) -> int:
    async with database.db_session() as session:
        return await session.scalar(select(func.count()).select_from(MemoryJobRow))


async def test_registers_unregistered_windows_and_confirms(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        first, second = facts("w1", day=1), facts("w2", day=2)
        service = delivery(store, first, second)

        scan = await service.register_pending_windows((DailyTaskBuilder(),))
        empty = await service.register_pending_windows((DailyTaskBuilder(),))
        registered = await store.read_registered_windows(MemoryChain.DAILY, ("w1", "w2"))
        jobs = await count_jobs(database)

    assert scan.registered == 2
    assert scan.failed == 0
    assert scan.acknowledged == 2 and empty.acknowledged == 0
    assert registered == {"w1", "w2"}
    assert jobs == 2


async def test_skips_windows_that_are_already_registered(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        first, second = facts("w1"), facts("w2", day=2)
        service = delivery(store, first, second)
        await service.register_window(first, DailyTaskBuilder())

        scan = await service.register_pending_windows((DailyTaskBuilder(),))
        registered = await store.read_registered_windows(MemoryChain.DAILY, ("w1", "w2"))

    assert scan.registered == 1
    assert registered == {"w1", "w2"}


async def test_single_window_failure_does_not_block_the_others(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        first, second = facts("w1"), facts("w2", day=2)
        service = delivery(store, first, second)

        class BrokenFirstWindow(DailyTaskBuilder):
            def build_tasks(self, item):
                if item.window_id == "w1":
                    raise RuntimeError("这一窗的数据坏了")
                return super().build_tasks(item)

        scan = await service.register_pending_windows((BrokenFirstWindow(),))
        registered = await store.read_registered_windows(MemoryChain.DAILY, ("w1", "w2"))

    assert scan.failed == 1
    assert scan.registered == 1
    assert registered == {"w2"}


async def test_incomplete_window_is_reported_and_skipped(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        broken = SealedWindowFacts(
            window_id="w1",
            conversation_id="c1",
            character_id="char",
            predecessor_window_id=None,
            sealed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            through_turn_seq=1,
            complete_count=1,
            turn_total=2,
            attribution_dates=(date(2026, 1, 1),),
        )
        good = facts("w2", day=2)
        service = delivery(store, broken, good)

        scan = await service.register_pending_windows((DailyTaskBuilder(),))
        registered = await store.read_registered_windows(MemoryChain.DAILY, ("w1", "w2"))

    assert scan.failed == 1
    assert scan.registered == 1
    assert registered == {"w2"}


async def test_empty_batch_confirms_nothing(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        service = delivery(store)

        scan = await service.register_pending_windows((DailyTaskBuilder(),))

    assert scan.acknowledged == 0
    assert (scan.registered, scan.failed) == (0, 0)


async def test_registering_the_same_window_twice_is_idempotent(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        item = facts("w1")
        service = delivery(store)

        first = await service.register_window(item, EmptyTopicBuilder())
        second = await service.register_window(item, EmptyTopicBuilder())

    assert first is RegistrationStatus.CREATED
    assert second is RegistrationStatus.EXISTS


async def test_ack_failure_replays_without_recreating_tasks(tmp_path):
    async with open_sqlite(tmp_path / "db") as database:
        await migrate(database)
        item = WindowSealedEvent(facts("w1"))
        pending = AsyncMock(return_value=(item,))
        ack = AsyncMock(side_effect=[RuntimeError("private text"), None])
        defer = AsyncMock()
        service = MemoryProductionService(SQLiteMemoryStore(database), pending, ack, defer)
        builders = (DailyTaskBuilder(),)
        first = await service.register_pending_windows(builders)
        second = await service.register_pending_windows(builders)
        assert first.failed == 1 and second.acknowledged == 1
        assert second.registered == 0 and await count_jobs(database) == 1
        defer.assert_awaited_once_with("w1", "RuntimeError")


async def test_partial_registration_retries_missing_chain(tmp_path):
    async with open_sqlite(tmp_path / "db") as database:
        await migrate(database)
        event = WindowSealedEvent(facts("w1"))
        ack, defer = AsyncMock(), AsyncMock()
        store = SQLiteMemoryStore(database)
        service = MemoryProductionService(store, AsyncMock(return_value=(event,)), ack, defer)

        class BrokenTopic(EmptyTopicBuilder):
            chain = MemoryChain.TOPIC

            def build_tasks(self, facts):
                raise RuntimeError("failed")

        await service.register_pending_windows((DailyTaskBuilder(), BrokenTopic()))
        ack.assert_not_awaited()
        defer.assert_awaited_once()
        await service.register_pending_windows((DailyTaskBuilder(), EmptyTopicBuilder()))
        ack.assert_awaited_once_with("w1")
        assert await count_jobs(database) == 1


async def test_busy_target_is_not_acknowledged():
    store = AsyncMock()
    store.register_window_tasks.return_value = RegistrationStatus.BUSY
    ack, defer = AsyncMock(), AsyncMock()
    service = MemoryProductionService(
        store, AsyncMock(return_value=(WindowSealedEvent(facts("w1")),)), ack, defer,
    )
    await service.register_pending_windows((DailyTaskBuilder(),))
    ack.assert_not_awaited()
    defer.assert_awaited_once()
    store.read_registered_windows.assert_not_awaited()
