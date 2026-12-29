"""验证记忆任务的阶段转移与建表约束。"""

def test_source_change_requeues_daily_generation_and_publication():
    transition = memory_task_state_machine.next_state
    daily = MemoryTaskKind.CREATE_DAILY
    assert transition(daily, "generate", Phase.RUNNING, JobEvent.SOURCE_CHANGED) == (
        "generate", Phase.READY,
    )
    assert transition(daily, "publish", Phase.RUNNING, JobEvent.SOURCE_CHANGED) == (
        "generate", Phase.READY,
    )
    for kind, stage, phase in (
        (daily, "review", Phase.RUNNING),
        (daily, "generate", Phase.READY),
        (MemoryTaskKind.EXTRACT_EVENTS, "generate", Phase.READY),
    ):
        with pytest.raises(KeyError):
            transition(kind, stage, phase, JobEvent.SOURCE_CHANGED)


from datetime import date, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from features.memory import migrate
from features.memory.domain.event.delta import EventDelta, EventDeltaKind, EventSettlementState
from features.memory.domain.job import MEMORY_RETRY, MemoryTask, MemoryTaskKind, memory_task_state_machine
from features.memory.store.orm_models import (
    MemoryEventCardRow, MemoryEventDeltaRow, MemoryJobRow, MemoryRegistrationRow,
)
from features.memory.script.module_db_schema import MEMORY_SCHEMA
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite
from shared.jobs import JobEvent, Phase
from shared.time import BackendTime


EXPECTED_STAGES = {
    MemoryTaskKind.CREATE_DAILY: ("generate", "review", "publish"),
    MemoryTaskKind.EXTRACT_EVENTS: ("generate", "review", "index", "activate"),
    MemoryTaskKind.CONSOLIDATE_TOPIC: ("generate", "review", "segment", "index", "activate"),
    MemoryTaskKind.EXTRACT_PROFILE: ("generate", "review", "publish"),
}


def test_retry_limit_and_delays():
    for count, seconds in enumerate((5, 15, 60, 300, 900, 3600, 10800, 21600), start=1):
        assert MEMORY_RETRY.retry_delay(count) == timedelta(seconds=seconds)
        assert MEMORY_RETRY.should_retry(count)
    assert not MEMORY_RETRY.should_retry(9)


def test_every_kind_walks_its_stages_to_done():
    assert set(EXPECTED_STAGES) == set(MemoryTaskKind)
    for kind, stages in EXPECTED_STAGES.items():
        stage, phase = memory_task_state_machine.initial_stage(kind), Phase.READY
        stage, phase = memory_task_state_machine.next_state(kind, stage, phase, JobEvent.CLAIMED)
        assert phase is Phase.RUNNING

        walked = [stage]
        while phase is not Phase.DONE:
            stage, phase = memory_task_state_machine.next_state(kind, stage, phase, JobEvent.DONE)
            if phase is Phase.RUNNING:
                walked.append(stage)

        assert tuple(walked) == stages


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (JobEvent.FAILED, Phase.READY),
        (JobEvent.EXPIRED, Phase.READY),
        (JobEvent.PERMANENT, Phase.FAILED),
    ],
)
def test_running_events_keep_the_stage(event, expected):
    for kind, stages in EXPECTED_STAGES.items():
        for stage in stages:
            next_stage, phase = memory_task_state_machine.next_state(kind, stage, Phase.RUNNING, event)
            assert (next_stage, phase) == (stage, expected)


def test_only_failed_jobs_can_reopen():
    for kind, stages in EXPECTED_STAGES.items():
        for stage in stages:
            assert memory_task_state_machine.next_state(kind, stage, Phase.FAILED, JobEvent.REOPENED) == (
                stage, Phase.READY,
            )
            with pytest.raises(KeyError):
                memory_task_state_machine.next_state(kind, stage, Phase.READY, JobEvent.REOPENED)
            with pytest.raises(KeyError):
                memory_task_state_machine.next_state(kind, stage, Phase.OBSOLETE, JobEvent.REOPENED)


def test_superseded_results_become_obsolete():
    for kind, stages in EXPECTED_STAGES.items():
        for stage in stages:
            for phase in (Phase.READY, Phase.RUNNING):
                assert memory_task_state_machine.next_state(kind, stage, phase, JobEvent.SUPERSEDED) == (
                    stage, Phase.OBSOLETE,
                )


def test_undefined_transitions_raise():
    with pytest.raises(KeyError):
        memory_task_state_machine.next_state(MemoryTaskKind.CREATE_DAILY, "missing", Phase.READY, JobEvent.CLAIMED)
    with pytest.raises(KeyError):
        memory_task_state_machine.next_state(MemoryTaskKind.CREATE_DAILY, "generate", Phase.READY, JobEvent.DONE)
    with pytest.raises(ValueError):
        memory_task_state_machine.next_state("unknown", "generate", Phase.READY, JobEvent.CLAIMED)


def test_task_factories_define_keys_and_stage():
    daily = MemoryTask.create_daily(
        window_id="w1", character_id="c1", memory_date=date(2026, 1, 5),
    )
    assert (daily.kind, daily.stage) == (MemoryTaskKind.CREATE_DAILY, "generate")
    assert daily.dedupe_key == "2026-01-05"
    assert daily.target_key == "c1:2026-01-05"
    assert daily.serial_key == daily.target_key
    assert daily.progress.memory_date == date(2026, 1, 5)

    events = MemoryTask.extract_events(window_id="w1", character_id="c1")
    assert (events.kind, events.stage) == (MemoryTaskKind.EXTRACT_EVENTS, "generate")
    assert events.dedupe_key == "w1"
    assert events.target_key == "c1"
    assert events.progress.cards is None


def job_values(**overrides):
    """构造一行任务的最小必填字段。"""
    now = BackendTime.now()
    values = {
        "job_id": "job-1",
        "job_type": MemoryTaskKind.CREATE_DAILY.value,
        "character_id": "c1",
        "window_id": "w1",
        "scope": "production",
        "stage": "generate",
        "state": "ready",
        "dedupe_key": "2026-01-01",
        "target_key": "c1:2026-01-01",
        "serial_key": "c1",
        "priority": 0,
        "attempt": 0,
        "failure_count": 0,
        "available_at": now,
        "created_at": now,
        "updated_at": now,
    }
    values.update(overrides)
    return values


async def test_migration_creates_tables_and_is_idempotent(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        await migrate(database)
        async with database.db_session() as session:
            rows = await session.execute(
                text("SELECT name FROM sqlite_schema WHERE type = 'table' AND name LIKE 'memory_%'")
            )
            tables = {row[0] for row in rows}

    assert tables == {
        "memory_jobs", "memory_registrations",
        "memory_dailies", "memory_event_cards", "memory_document_versions",
        "memory_event_deltas",
        "memory_topics", "memory_reserved_revisions",
        "memory_snapshot_versions", "memory_snapshots",
    }


async def test_only_one_running_daily_per_target(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with database.transaction() as session:
            session.add(MemoryJobRow(**job_values(job_id="first", state="running")))
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                session.add(MemoryJobRow(**job_values(job_id="second", window_id="w2", state="running")))


async def test_finished_job_frees_its_target(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with database.transaction() as session:
            session.add(MemoryJobRow(**job_values(job_id="first", state="done")))
        async with database.transaction() as session:
            session.add(
                MemoryJobRow(**job_values(job_id="second", dedupe_key="2026-01-01-retry"))
            )


async def test_same_window_type_and_scope_dedupe_once(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with database.transaction() as session:
            session.add(MemoryJobRow(**job_values(job_id="first")))
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                session.add(
                    MemoryJobRow(**job_values(job_id="second", target_key="c1:2026-01-02"))
                )


async def test_unknown_state_is_rejected(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                session.add(MemoryJobRow(**job_values(state="pending")))


async def test_registration_is_unique_per_window_and_chain(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        now = BackendTime.now()
        async with database.transaction() as session:
            session.add(
                MemoryRegistrationRow(
                    window_id="w1", chain="daily", character_id="c1",
                    registered_at=now, source_order=0,
                )
            )
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                session.add(
                    MemoryRegistrationRow(
                        window_id="w1", chain="daily", character_id="c1",
                        registered_at=now + timedelta(seconds=1),
                    )
                )
        async with database.transaction() as session:
            session.add(
                MemoryRegistrationRow(
                    window_id="w1", chain="event", character_id="c1", registered_at=now,
                )
            )


async def test_v5_queues_existing_daily_jobs_without_weakening_other_chains(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((
            ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:4]),
        ))
        async with database.transaction() as session:
            await session.execute(MemoryJobRow.__table__.insert().values(**job_values(job_id="old")))
        await SchemaMigrator(database).apply((
            ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:5]),
        ))
        async with database.transaction() as session:
            row = (await session.execute(
                text("SELECT serial_key, target_key FROM memory_jobs WHERE job_id = 'old'")
            )).one()
            assert row.serial_key == row.target_key
            await session.execute(MemoryJobRow.__table__.insert().values(**job_values(job_id="later", window_id="w2")))
            await session.execute(MemoryJobRow.__table__.insert().values(**job_values(job_id="obj", job_type="extract_events")))
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                await session.execute(MemoryJobRow.__table__.insert().values(**job_values(
                    job_id="obj2", job_type="extract_events", window_id="w2",
                )))


async def test_v9_marks_only_completed_daily_jobs(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((
            ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:8]),
        ))
        async with database.transaction() as session:
            for key, state in (("old", "done"), ("failed", "failed"), ("waiting", "ready")):
                await session.execute(MemoryJobRow.__table__.insert().values(
                    **job_values(job_id=key, window_id=key, state=state),
                ))
        await migrate(database)
        async with database.db_session() as session:
            assert (await session.get(MemoryJobRow, "old")).completed_by == "old"
            assert (await session.get(MemoryJobRow, "failed")).completed_by is None
            assert (await session.get(MemoryJobRow, "waiting")).completed_by is None


async def test_v6_adds_seal_time_without_rewriting_existing_values(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((
            ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:5]),
        ))
        async with database.transaction() as session:
            await session.execute(text("""
                INSERT INTO memory_registrations
                    (window_id, chain, character_id, source_order, registered_at)
                VALUES ('w', 'daily', 'c', 1767225600123456, '2026-01-02T00:00:00+00:00'),
                       ('w', 'topic', 'c', 3, '2026-01-02T00:00:00+00:00')
            """))
        await migrate(database)
        async with database.db_session() as session:
            daily = await session.get(MemoryRegistrationRow, ("w", "daily"))
            topic = await session.get(MemoryRegistrationRow, ("w", "topic"))
            # 旧行没有封存时间：留空、按最早排队；source_order 是主题批次的次序，不换算成时间。
            assert daily.sealed_at is None and daily.source_order == 1767225600123456
            assert topic.sealed_at is None and topic.source_order == 3


async def test_v13_allows_queued_event_and_topic_jobs_while_keeping_running_exclusive(tmp_path):
    async with open_sqlite(tmp_path / "v13.db") as database:
        await migrate(database)
        async with database.transaction() as session:
            session.add(MemoryJobRow(**job_values(
                job_id="e1", job_type="extract_events", window_id="w1",
                target_key="c:2026-08-12", serial_key="c:2026-08-12", state="ready",
            )))
            session.add(MemoryJobRow(**job_values(
                job_id="e2", job_type="extract_events", window_id="w2",
                target_key="c:2026-08-12", serial_key="c:2026-08-12", state="ready",
            )))
            session.add(MemoryJobRow(**job_values(
                job_id="r1", job_type="extract_events", window_id="w3",
                target_key="c:2026-08-13", serial_key="c:2026-08-13", state="running",
            )))
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                session.add(MemoryJobRow(**job_values(
                    job_id="r2", job_type="extract_events", window_id="w4",
                    target_key="c:2026-08-13", serial_key="c:2026-08-13", state="running",
                )))


async def test_v13_tracks_event_card_acquire_date_and_evidence_only_deltas(tmp_path):
    now = BackendTime.now()
    day1 = date(2026, 8, 12)
    async with open_sqlite(tmp_path / "v13_event.db") as database:
        await migrate(database)
        async with database.transaction() as session:
            session.add(MemoryEventCardRow(
                card_id="card1", character_id="c1", name="考研准备", state="staged",
                acquire_date=day1, current_revision=1, forgetfulness=1, created_at=now, updated_at=now,
            ))
            session.add_all([
                MemoryEventDeltaRow(
                    delta_id="d1", character_id="c1", card_id="card1", acquire_date=day1,
                    source_window_id="w1", source_job_id="j1", prev_revision=None, next_revision=1,
                    delta_kind="create", changes_json={"entry_ids": ["e1"]}, created_at=now,
                ),
                MemoryEventDeltaRow(
                    delta_id="d2", character_id="c1", card_id="card1", acquire_date=day1,
                    source_window_id="w2", source_job_id="j3", prev_revision=1, next_revision=1,
                    delta_kind="evidence_only", changes_json={"entry_ids": ["e1"]}, created_at=now,
                ),
            ])
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                session.add(MemoryEventDeltaRow(
                    delta_id="d3", character_id="c1", card_id="card1", acquire_date=day1,
                    source_window_id="w1", source_job_id="j1", prev_revision=1, next_revision=2,
                    delta_kind="update", changes_json={"entry_ids": ["e2"]}, created_at=now,
                ))
        async with database.db_session() as session:
            card = await session.get(MemoryEventCardRow, "card1")
            assert card.acquire_date == day1
            d1 = await session.get(MemoryEventDeltaRow, "d1")
            d2 = await session.get(MemoryEventDeltaRow, "d2")
            assert d1.prev_revision is None and d1.next_revision == 1
            assert d2.prev_revision == 1 and d2.next_revision == 1 and d2.delta_kind == "evidence_only"


def test_event_delta_validates_revision_rules():
    now = BackendTime.now()
    day = date(2026, 8, 12)
    created = EventDelta("d1", "c1", "card1", day, "w1", "j1", None, 1, EventDeltaKind.CREATE, {}, now)
    assert not created.settlement_state.is_settled
    assert EventSettlementState.INTEGRATED.is_settled
    EventDelta("d2", "c1", "card1", day, "w2", "j2", 1, 1, EventDeltaKind.EVIDENCE_ONLY, {}, now)
    EventDelta("d3", "c1", "card1", day, "w3", "j3", 1, 2, EventDeltaKind.UPDATE, {}, now)
    with pytest.raises(ValueError, match="prev_revision"):
        EventDelta("bad1", "c1", "card1", day, "w1", "j1", 1, 1, EventDeltaKind.CREATE, {}, now)
    with pytest.raises(ValueError, match="一致"):
        EventDelta("bad2", "c1", "card1", day, "w1", "j1", 1, 2, EventDeltaKind.EVIDENCE_ONLY, {}, now)
    EventDelta("d4", "c1", "card1", day, "w4", "j4", 42, 7, EventDeltaKind.UPDATE, {}, now)
    with pytest.raises(ValueError, match="不同于"):
        EventDelta("bad3", "c1", "card1", day, "w1", "j1", 2, 2, EventDeltaKind.UPDATE, {}, now)
