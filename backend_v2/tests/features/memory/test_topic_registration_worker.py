"""验证 Topic 登记轮询器的启动补扫、事件发布唤醒、积压续跑与防退避空转。"""

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

from sqlalchemy import select

from contracts.character import CharacterProfile
from features.memory import migrate
from features.memory.config import MemoryConfig
from features.memory.domain.event.card import CardActor, CardEvent, EventCard
from features.memory.domain.event.delta import EventDeltaKind, EventSettlementState
from features.memory.domain.event.extraction import EventCardResult
from features.memory.domain.event.progress import EventJobProgress
from features.memory.domain.job import ClaimedMemoryJob, MemoryTaskKind, StageCommitResult
from features.memory.domain.topic.progress import TopicJobProgress
from features.memory.production.topic.generator import TopicGenerator
from features.memory.production.topic.input_processor import TopicInputProcessor
from features.memory.memory_processing import MemoryJobExecutor
from features.memory.production.topic.output_parser import TopicOutputParser
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.runtime import MemoryRuntime
from features.memory import MemoryProductionService
from features.memory.store.orm_models import MemoryEventDeltaRow, MemoryJobRow
from infrastructure.sqlite import open_sqlite
from shared.errors import TemporaryFailure
from shared.jobs import JobFailure, Phase
from shared.llm import LlmResponse
from .test_event_input import _insert_card


DAY = date(2026, 8, 12)
TOPIC_KIND = MemoryTaskKind.CONSOLIDATE_TOPIC


async def _insert_delta(
    db, *, delta_id: str, character_id: str, card_id: str, source_job_id: str, created_at: datetime,
) -> None:
    async with db.transaction() as session:
        session.add(MemoryEventDeltaRow(
            delta_id=delta_id,
            character_id=character_id,
            card_id=card_id,
            acquire_date=DAY,
            source_window_id="w1",
            source_job_id=source_job_id,
            prev_revision=None,
            next_revision=1,
            delta_kind=EventDeltaKind.CREATE.value,
            changes_json={"changed_entry_ids": ["e1"]},
            settlement_state=EventSettlementState.PENDING.value,
            created_at=created_at,
        ))


def _make_runtime(store: SQLiteMemoryStore, *, topic_poll: float = 30.0) -> tuple[MemoryProductionService, MemoryRuntime]:
    config = MemoryConfig(_env_file=None, topic_polling_interval=topic_poll)
    service = MemoryProductionService(store, AsyncMock(return_value=()), AsyncMock(), AsyncMock())
    runtime = MemoryRuntime(store, service, config, AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock())
    return service, runtime


async def test_startup_sweep_recovers_missed_notification_and_idle_creates_nothing(tmp_path):
    t0 = datetime(2026, 8, 12, 10, 0, tzinfo=timezone.utc)
    async with open_sqlite(tmp_path / "sweep.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        service, runtime = _make_runtime(store)

        # 空闲启动：不创建任何 Topic 任务。
        assert await service.register_pending_topics() == 0
        async with db.db_session() as session:
            assert (await session.scalars(select(MemoryJobRow))).all() == []

        # 模拟进程重启前已有未结算增量（丢失了发布通知）。
        await _insert_delta(db, delta_id="d1", character_id="c1", card_id="card-1", source_job_id="ej1", created_at=t0)

        async with runtime.topic_registration_polling_worker():
            for _ in range(40):
                async with db.db_session() as session:
                    jobs = (await session.scalars(
                        select(MemoryJobRow).where(MemoryJobRow.job_type == TOPIC_KIND)
                    )).all()
                if jobs:
                    break
                await asyncio.sleep(0.02)

        assert len(jobs) == 1
        assert jobs[0].character_id == "c1" and jobs[0].state == Phase.READY


async def test_event_done_wakes_topic_worker_only_when_deltas_exist(tmp_path):
    async with open_sqlite(tmp_path / "wake.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        _, runtime = _make_runtime(store)
        worker = runtime.topic_registration_polling_worker()
        generator = AsyncMock()
        store.complete_memory_stage = AsyncMock(return_value=StageCommitResult.COMMITTED)
        executor = MemoryJobExecutor(
            store, {MemoryTaskKind.EXTRACT_EVENTS: generator}, wake_topic_polling=worker.wake,
        )

        card = EventCard(
            card_id="card-1", character_id="c1", name="考研准备",
            events=(CardEvent(
                entry_id="e1", actor=CardActor.USER, statement="决定考研",
                acquire_time=DAY, source_turn_ids=("t1",), evidence_quotes=("考研",),
            ),),
        )
        # 1. 零卡 Event 完成不唤醒 Topic 轮询器。
        empty_job = ClaimedMemoryJob(
            "ej-empty", MemoryTaskKind.EXTRACT_EVENTS, "c1", "w1", "activate", 1,
            EventJobProgress(cards=(), acquire_date=DAY),
        )
        generator.execute_stage.return_value = empty_job.progress
        await executor.execute(empty_job)
        assert not worker._poll_requested.is_set()

        # 2. 仅调整淡忘属性（delta_kind=None）也不唤醒。
        forget_job = ClaimedMemoryJob(
            "ej-forget", MemoryTaskKind.EXTRACT_EVENTS, "c1", "w1", "activate", 1,
            EventJobProgress(cards=(EventCardResult(card, None, ()),), acquire_date=DAY),
        )
        generator.execute_stage.return_value = forget_job.progress
        await executor.execute(forget_job)
        assert not worker._poll_requested.is_set()

        # 3. 产生真实增量（CREATE / UPDATE / EVIDENCE_ONLY）立即唤醒。
        delta_job = ClaimedMemoryJob(
            "ej-delta", MemoryTaskKind.EXTRACT_EVENTS, "c1", "w1", "activate", 1,
            EventJobProgress(cards=(EventCardResult(card, EventDeltaKind.EVIDENCE_ONLY, ("e1",)),), acquire_date=DAY),
        )
        generator.execute_stage.return_value = delta_job.progress
        store.complete_memory_stage.return_value = StageCommitResult.LEASE_LOST
        await executor.execute(delta_job)
        assert not worker._poll_requested.is_set()
        store.complete_memory_stage.return_value = StageCommitResult.COMMITTED
        await executor.execute(delta_job)
        assert worker._poll_requested.is_set()


async def test_backlog_continuation_drains_over_five_cards_and_backoff_does_not_duplicate(tmp_path):
    t0 = datetime(2026, 8, 12, 10, 0, tzinfo=timezone.utc)
    settled_batches: list[tuple[str, ...]] = []
    stages = []

    async def handle(context):
        job = context.job
        stages.append(job.stage)
        progress = job.topic_progress
        if job.stage == "review":
            return replace(progress, assessed_delta_ids=progress.delta_ids)
        if job.stage == "activate":
            # 生成器只提交审核结果，正式结算由仓储完成。
            settled_batches.append(progress.card_ids)
        return progress

    async with open_sqlite(tmp_path / "backlog.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        service, runtime = _make_runtime(store, topic_poll=300.0)
        writer = AsyncMock()
        writer.write.side_effect = [
            LlmResponse("m", '{"applications":[],"pending_event_card_ids":[1,2,3,4,5]}'),
            LlmResponse("m", '{"applications":[],"pending_event_card_ids":[1,2]}'),
        ]
        processor = TopicInputProcessor(store, AsyncMock(return_value=CharacterProfile("绊", "哥哥", "角色卡", "系统")))
        generator = TopicGenerator(
            processor, TopicOutputParser(), AsyncMock(),
            writer=writer, review_writer=AsyncMock(), append_usage=store.append_memory_usage,
        )
        # 仅在测试中模拟后续阶段，正式生成器的占位方法禁止直接结算。
        generator.review = generator.segment = generator.index = generator.activate = handle

        # 单次事件发布 7 张不同卡：应自动分成 5 + 2 两批续跑消化完毕。
        for idx in range(7):
            cid = f"card-{idx + 1}"
            card = EventCard(
                card_id=cid, character_id="c1", name=f"事项{idx + 1}",
                events=(CardEvent(
                    entry_id=f"e-{idx + 1}", actor=CardActor.USER, statement=f"推进事项{idx + 1}",
                    acquire_time=DAY, source_turn_ids=(f"t-{idx + 1}",), evidence_quotes=(f"原话{idx + 1}",),
                ),),
            )
            await _insert_card(db, card, DAY)
            await _insert_delta(
                db, delta_id=f"d{idx + 1}", character_id="c1", card_id=cid,
                source_job_id="ej-big", created_at=t0 + timedelta(seconds=idx),
            )

        async with (
            runtime.build_dispatcher({TOPIC_KIND: generator}, polling_interval=30.0),
            runtime.topic_registration_polling_worker(),
        ):
            async with asyncio.timeout(5):
                while await store.list_characters_with_pending_event_deltas():
                    await asyncio.sleep(0.02)

        assert stages == ["review", "segment", "index", "activate"] * 2
        async with db.db_session() as session:
            jobs = (await session.scalars(select(MemoryJobRow))).all()
            assert len(jobs) == 2 and all(job.state == Phase.DONE for job in jobs)
            deltas = (await session.scalars(select(MemoryEventDeltaRow))).all()
            assert all(d.settled_at and d.settlement_state == EventSettlementState.ASSESSED for d in deltas)
        assert [len(batch) for batch in settled_batches] == [5, 2]
        assert await service.register_pending_topics() == 0

        # 验证退避中的任务不会被反复重复登记。
        await _insert_delta(db, delta_id="d8", character_id="c1", card_id="card-8", source_job_id="ej-2", created_at=t0 + timedelta(minutes=1))
        first_job_id = await store.register_topic_job("c1")
        assert first_job_id is not None
        claimed = await store.claim_memory_job(first_job_id, frozenset({TOPIC_KIND}))
        assert claimed is not None
        await store.fail_memory_job(claimed.job_id, claimed.attempt, JobFailure.from_exception(TemporaryFailure("限流")))

        # 退避期间轮询多次均不重复创建任务。
        assert await service.register_pending_topics() == 0
        assert await service.register_pending_topics() == 0
