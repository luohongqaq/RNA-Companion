"""验证事件并行采样、审核合稿、持久化恢复与底稿冲突。"""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from contracts.character import CharacterProfile
from contracts.conversation import WindowSource
from features.memory import migrate
from features.memory.config import MemoryConfig
from features.memory.domain.event.delta import EventDeltaKind
from features.memory.domain.event.extraction import EventOutputError
from features.memory.domain.event.progress import EventJobProgress
from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.job import (
    ClaimedMemoryJob, LLM_OUTPUT_ATTEMPTS_EXHAUSTED, MemoryTask, MemoryTaskKind, StageCommitResult,
)
from features.memory.domain.registration import MemoryChain, MemoryRegistration
from features.memory.production.base import MemoryLeaseLost
from features.memory.production.event.generator import EventGenerator
from features.memory.production.event.input_processor import EventInputProcessor
from features.memory.memory_processing import MemoryJobExecutor
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.production.event.output_parser import EventOutputParser
from features.memory.runtime import MemoryRuntime
from features.memory.store.orm_models import MemoryDocumentVersionRow, MemoryEventCardRow, MemoryJobRow
from shared.errors import PermanentFailure, TemporaryFailure
from shared.jobs import Phase
from shared.llm import LlmResponse
from shared.time import BackendTime
from infrastructure.sqlite import open_sqlite
from .test_event_input import _insert_card, make_turn
from .test_event_output import _published_card


KIND = MemoryTaskKind.EXTRACT_EVENTS
KINDS = frozenset({KIND})
DAY = _published_card().acquire_date
EMPTY = LlmResponse("glm", '{"selection_notes":[],"event_cards":[]}')
BAD = LlmResponse("glm", "bad")
UPDATE = LlmResponse("review", json.dumps({
    "selection_notes": [{"item": "分类", "decision": "keep", "reason": "补充证据", "source_turn_ids": [1]}],
    "event_cards": [{"card_ref": 1, "acquire_date": DAY.isoformat(),
                     "events": [{"entry_ref": 1, "source_turn_ids": [1]}]}],
}))


def processor(store):
    return EventInputProcessor(
        store, AsyncMock(return_value=None),
        AsyncMock(return_value=WindowSource("conv1", (make_turn("w1", "t1", 1, DAY),), None)),
        AsyncMock(return_value=CharacterProfile("绊", "主人", "角色卡", "系统")),
    )


def setup_generation():
    store = AsyncMock()
    store.read_pending_event_windows.return_value = ("w1",)
    store.read_same_day_event_cards.return_value = ()
    generator = EventGenerator(
        processor(store), EventOutputParser(), AsyncMock(),
        writer=AsyncMock(), review_writer=AsyncMock(), append_usage=store.append_memory_usage,
    )
    job = ClaimedMemoryJob("j", KIND, "c1", "w1", "generate", 1, EventJobProgress(acquire_date=DAY))
    return generator, MemoryJobExecutionContext(job)


async def test_parallel_partial_success_and_independent_feedback():
    generator, context = setup_generation()
    started = []
    ready = asyncio.Event()

    async def sample(messages):
        if len(messages) > 2:
            assert messages[2].content == "bad" and "PREVIOUS_ERRORS" in messages[3].content
            return replace(EMPTY, content=EMPTY.content + " ")
        started.append(asyncio.current_task())
        slot = len(started)
        if slot == 3:
            ready.set()
        await asyncio.wait_for(ready.wait(), 2)
        if slot == 1:
            return BAD
        if slot == 2:
            raise TemporaryFailure("限流")
        return EMPTY

    generator.writer.write.side_effect = sample
    progress = await generator.generate(context)
    assert len(set(started)) == 3
    assert progress.candidates == (EMPTY.content + " ", EMPTY.content)
    assert "PREVIOUS_ERRORS" not in progress.review_source.payload
    assert generator.writer.write.await_count == 4
    assert {call.args[2]["call_seq"] for call in generator.append_usage.await_args_list} == {1, 3, 4}


@pytest.mark.parametrize("failure", [TemporaryFailure("网络"), PermanentFailure("密钥")])
async def test_no_valid_candidate_preserves_service_failure(failure):
    generator, context = setup_generation()
    generator.writer.write.side_effect = failure
    with pytest.raises(type(failure)):
        await generator.generate(context)
    assert generator.writer.write.await_count == 3


async def test_one_success_survives_two_exhausted_outputs_and_review_is_bounded():
    generator, context = setup_generation()
    generator.writer.write.side_effect = [EMPTY] + [BAD] * 6
    progress = await generator.generate(context)
    assert progress.candidates == (EMPTY.content,)
    context.job = replace(context.job, stage="review", progress=progress)
    generator.review_writer.write.return_value = BAD
    with pytest.raises(EventOutputError) as exc:
        await generator.review(context)
    assert exc.value.error_type == LLM_OUTPUT_ATTEMPTS_EXHAUSTED
    assert generator.review_writer.write.await_count == 3
    assert generator.writer.write.await_count == 7


@pytest.mark.parametrize("first,second,expected", [
    (BAD, BAD, EventOutputError),
    (BAD, TemporaryFailure("限流"), TemporaryFailure),
    (TemporaryFailure("限流"), PermanentFailure("配置"), PermanentFailure),
])
async def test_mixed_failure_priority(first, second, expected):
    generator, context = setup_generation()
    generator.writer.write.side_effect = [first, second] + [BAD] * 9
    with pytest.raises(expected) as exc:
        await generator.generate(context)
    assert type(exc.value) is expected
    if expected is EventOutputError:
        assert exc.value.error_type == LLM_OUTPUT_ATTEMPTS_EXHAUSTED
        assert generator.writer.write.await_count == 9


def test_event_generation_count_uses_environment(monkeypatch):
    monkeypatch.setenv("RNA_V2_MEMORY_EVENT_GENERATION_COUNT", "2")
    assert MemoryConfig(_env_file=None).event_generation_count == 2


async def test_lease_loss_cancels_other_samples():
    generator, context = setup_generation()
    cancelled = []
    started = []

    async def sample(messages):
        started.append(True)
        if len(started) == 3:
            return EMPTY
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    generator.writer.write.side_effect = sample
    generator.append_usage.return_value = False
    with pytest.raises(MemoryLeaseLost):
        await asyncio.wait_for(generator.generate(context), 2)
    assert len(cancelled) == 2


async def register(database):
    await migrate(database)
    store = SQLiteMemoryStore(database)
    await _insert_card(database, _published_card().card, DAY)
    task = MemoryTask.extract_events(window_id="w1", character_id="c1", acquire_date=DAY)
    await store.register_window_tasks(MemoryRegistration("w1", MemoryChain.EVENT, "c1"), [task])
    job = await store.claim_memory_job(task.job_id, KINDS)
    runtime = MemoryRuntime(
        store, AsyncMock(), MemoryConfig(_env_file=None, event_generation_count=3),
        AsyncMock(), AsyncMock(), AsyncMock(), processor(store),
    )
    generator = runtime.generator_factory.build_event_generator(index_store=AsyncMock())
    generator.writer.write.return_value = UPDATE
    generator.review_writer.write.return_value = UPDATE
    return store, generator, job


async def test_interrupted_samples_only_call_missing_slot(tmp_path):
    """两份采样已入库时中断，重新领取只调用尚未返回的第三份。"""
    async with open_sqlite(tmp_path / "partial.db") as db:
        store, generator, job = await register(db)
        saved = asyncio.Event()
        calls = 0

        async def respond(messages):
            nonlocal calls
            calls += 1
            if calls == 3:
                await asyncio.Event().wait()
            return UPDATE if calls == 1 else EMPTY

        async def record(job_id, attempt, usage, sample):
            accepted = await store.append_memory_usage(job_id, attempt, usage, sample)
            async with db.db_session() as session:
                result = (await session.get(MemoryJobRow, job_id)).result_json
            if len(result["usage"]) == 2:
                saved.set()
            return accepted

        generator.append_usage = record
        generator.writer.write.side_effect = respond
        task = asyncio.create_task(generator.generate(MemoryJobExecutionContext(job)))
        try:
            await asyncio.wait_for(saved.wait(), 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await store.reset_interrupted_memory_jobs()
        resumed = await store.claim_memory_job(job.job_id, KINDS)
        assert set(resumed.llm_call_progress.samples) == {"0", "1"}
        generator.input_processor.prepare_event = AsyncMock(side_effect=AssertionError("不能重新取材"))
        generator.writer.write.side_effect = [UPDATE]
        generated = await generator.generate(MemoryJobExecutionContext(resumed))
        assert generated.candidates == (UPDATE.content, EMPTY.content, UPDATE.content)
        assert generator.writer.write.await_count == 4
        assert await store.complete_memory_stage(job.job_id, resumed.attempt, generated) is StageCommitResult.COMMITTED
        async with db.db_session() as session:
            result = (await session.get(MemoryJobRow, job.job_id)).result_json
        assert "llm_call_progress" not in result and len(result["usage"]) == 3


async def test_restart_after_generation_and_review_preserves_materials_and_usage(tmp_path):
    async with open_sqlite(tmp_path / "restart.db") as db:
        store, generator, job = await register(db)
        generated = await generator.generate(MemoryJobExecutionContext(job))
        assert generated.cards is None and generated.candidates == (UPDATE.content,) * 3
        assert generated.review_source.turn_window_ids == ("w1",)
        assert "system_prompt" not in generated.to_json()["review_source"]
        assert await store.complete_memory_stage(job.job_id, job.attempt, generated) is StageCommitResult.COMMITTED
        assert await store.reset_interrupted_memory_jobs() == 1
        review = await store.claim_memory_job(job.job_id, KINDS)
        assert review.stage == "review" and review.progress == generated
        assert await store.complete_memory_stage(job.job_id, job.attempt, generated) is StageCommitResult.LEASE_LOST
        generator.review_writer.write.side_effect = [BAD, UPDATE]
        reviewed = await generator.execute_stage(MemoryJobExecutionContext(review))
        messages = generator.review_writer.write.await_args.args[0]
        prompt, payload = messages[0].content, json.loads(messages[1].content)
        assert "主人" in prompt and "合稿" in prompt
        assert payload["CANDIDATES"] == list(generated.candidates)
        assert payload["WINDOW_TURNS"] == generated.review_source.payload["WINDOW_TURNS"]
        assert "PREVIOUS_ERRORS" in messages[-1].content and "CANDIDATES" not in generated.review_source.payload
        assert await store.complete_memory_stage(job.job_id, review.attempt, reviewed) is StageCommitResult.COMMITTED
        await store.reset_interrupted_memory_jobs()
        index = await store.claim_memory_job(job.job_id, KINDS)
        assert index.stage == "index" and index.progress == reviewed
        item, = index.progress.cards
        assert item.delta_kind == EventDeltaKind.EVIDENCE_ONLY
        assert item.changed_entry_ids == (item.card.events[0].entry_id,)
        assert item.card.events[0].source_turn_ids == ("old-t1", "t1")
        assert index.progress.selection_notes[0].source_turn_ids == ("t1",)
        async with db.db_session() as session:
            row = await session.get(MemoryJobRow, job.job_id)
            assert sorted((u["stage"], u["call_seq"]) for u in row.result_json["usage"]) == [
                ("generate", 1), ("generate", 2), ("generate", 3), ("review", 1), ("review", 2),
            ]


async def test_review_outage_retries_only_review_and_empty_cards_are_valid(tmp_path):
    async with open_sqlite(tmp_path / "retry.db") as db:
        store, generator, job = await register(db)
        generator.writer.write.return_value = EMPTY
        generator.review_writer.write.side_effect = [TemporaryFailure("网络"), EMPTY]
        executor = MemoryJobExecutor(store, {KIND: generator})
        with pytest.raises(TemporaryFailure):
            await executor.execute(job)
        async with db.transaction() as session:
            row = await session.get(MemoryJobRow, job.job_id)
            assert row.stage == "review" and row.state == Phase.READY and row.failure_count == 1
            assert row.available_at > row.updated_at
            row.available_at = BackendTime.now()
        retry = await store.claim_memory_job(job.job_id, KINDS)
        reviewed = await generator.execute_stage(MemoryJobExecutionContext(retry))
        assert reviewed.cards == ()
        assert generator.writer.write.await_count == 3 and generator.review_writer.write.await_count == 2


async def test_late_registration_and_completed_window_do_not_reuse_candidates(tmp_path):
    async with open_sqlite(tmp_path / "late.db") as db:
        store, generator, job = await register(db)
        generated = await generator.generate(MemoryJobExecutionContext(job))
        older = MemoryTask.extract_events(window_id="w0", character_id="c1", acquire_date=DAY)
        await store.register_window_tasks(
            MemoryRegistration("w0", MemoryChain.EVENT, "c1", sealed_at=make_turn("w0", "t0", 1, DAY).accepted_reply.created_at),
            [older],
        )
        assert await store.complete_memory_stage(job.job_id, job.attempt, generated) is StageCommitResult.SOURCE_CHANGED
        async with db.transaction() as session:
            previous = await session.get(MemoryJobRow, older.job_id)
            previous.completed_by = job.job_id
        assert await store.claim_memory_job(older.job_id, KINDS) is None
        async with db.db_session() as session:
            previous = await session.get(MemoryJobRow, older.job_id)
            assert previous.state == Phase.OBSOLETE and previous.attempt == 0


@pytest.mark.parametrize("stage", ["generate", "review", "restart"])
@pytest.mark.parametrize("edit", ["evidence", "revision", "forgetfulness", "new_card"])
async def test_stale_event_snapshot_requeues_without_losing_usage(tmp_path, stage, edit):
    async with open_sqlite(tmp_path / "base.db") as db:
        store, generator, job = await register(db)
        context = MemoryJobExecutionContext(job)
        progress = await generator.generate(context)
        if stage != "generate":
            assert await store.complete_memory_stage(job.job_id, job.attempt, progress) is StageCommitResult.COMMITTED
            if stage == "review":
                context.job = replace(job, stage="review", progress=progress)
                progress = await generator.review(context)
            else:
                await store.reset_interrupted_memory_jobs()

        base = _published_card().card
        if edit == "new_card":
            await _insert_card(db, replace(base, card_id="new"), DAY)
        else:
            async with db.transaction() as session:
                meta = await session.get(MemoryEventCardRow, base.card_id)
                version = await session.get(MemoryDocumentVersionRow, (base.card_id, 1))
                if edit == "forgetfulness":
                    meta.forgetfulness = 0
                elif edit == "revision":
                    meta.current_revision = 2
                    session.add(MemoryDocumentVersionRow(
                        document_id=base.card_id, revision=2, parent_revision=1, kind="event",
                        content_hash=base.content_hash(), document_json=base.to_json(),
                        format_version=base.format_version, created_at=BackendTime.now(),
                    ))
                else:
                    first = replace(base.events[0], source_turn_ids=("old-t1", "extra"))
                    changed = replace(base, events=(first, *base.events[1:]))
                    assert changed.content_hash() == base.content_hash()
                    version.document_json = changed.to_json()
        if stage != "restart":
            status = await store.complete_memory_stage(job.job_id, job.attempt, progress)
            assert status is StageCommitResult.SOURCE_CHANGED
        fresh = await store.claim_memory_job(job.job_id, KINDS)
        assert fresh.stage == "generate" and fresh.progress == EventJobProgress(acquire_date=DAY)
        async with db.db_session() as session:
            row = await session.get(MemoryJobRow, job.job_id)
            assert row.failure_count == 0
            assert len(row.result_json["usage"]) == (4 if stage == "review" else 3)
