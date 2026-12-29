"""用隔离 SQLite、Qdrant 与替身模型验证从封窗到主题发布的完整生产链。"""

import json
from dataclasses import replace
from datetime import date
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from contracts.character import CharacterProfile
from contracts.conversation import WindowSealedEvent, WindowSource
from features.memory import MemoryConfig, build_memory_runtime, migrate
from features.memory.domain.index_representation import EventIndexDocument
from features.memory.domain.topic.index_representation import TopicIndexDocument
from features.memory.domain.job import MemoryTaskKind, StageCommitResult
from features.memory.domain.topic.document import TopicSegment
from features.memory.domain.topic.retrieval import TopicRecallConfig
from features.memory.production.topic.input_processor import TopicInputProcessor
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory import MemoryProductionService
from features.memory.window_task_builder import DailyTaskBuilder, EventTaskBuilder
from features.memory.vector.qdrant_index_store import EVENT_COLLECTION, TOPIC_COLLECTION, QdrantMemoryIndexStore
from features.memory.store.orm_models import (
    MemoryEventCardRow, MemoryEventDeltaRow, MemoryJobRow, MemoryTopicRow, MemoryDocumentVersionRow,
)
from infrastructure.qdrant import open_qdrant
from infrastructure.sqlite import open_sqlite
from shared.jobs import Phase
from shared.llm import LlmResponse
from shared.time import BackendTime
from tests.support.wait_until import wait_until
from .test_daily_generation import output, turn
from .test_event_indexing import StubDenseEncoder
from .test_event_input import _insert_card
from .test_generators import review_response
from .test_memory_runtime import facts
from .test_topic_generation import _add_entry, _apply_operations, _card, _insert_topic, D2
from .test_topic_job import _insert_delta
from .test_topic_review_segment import _layout, _review, _segment, _progress


DAY = date(2026, 1, 1)


async def test_backfill_only_daily_registered_windows_once(tmp_path):
    async with open_sqlite(tmp_path / "history.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock(), batch_size=1)
        old = replace(facts("old"), attribution_dates=(DAY, date(2026, 1, 2)))
        new = facts("new", minutes=1)
        await service.register_window(old, DailyTaskBuilder())
        pages = AsyncMock(side_effect=[(old,), (new,), ()] * 2)
        for _ in range(2):
            await service.backfill_window_chain(pages, EventTaskBuilder())
        assert pages.await_args_list[1].args == ((old.sealed_at, old.window_id), 1)
        async with db.transaction() as session:
            tasks = (await session.scalars(select(MemoryJobRow).where(
                MemoryJobRow.job_type == MemoryTaskKind.EXTRACT_EVENTS))).all()
            assert [row.window_id for row in tasks] == ["old", "old"]
            tasks[0].completed_by = tasks[0].job_id
        assert not await service.is_window_topic_complete("old")


def _respond(messages, review=False):
    payload = json.loads(messages[1].content)
    if "SAME_DAY_EVENT_CARDS" in payload:
        body = {"selection_notes": [], "event_cards": [{
            "card_ref": None, "acquire_date": DAY.isoformat(), "name": "读书会",
            "events": [{
                "entry_ref": None, "corrects_entry_ref": None, "actor": "user",
                "statement": "完成共读", "acquire_time": DAY.isoformat(),
                "occurrence_time": DAY.isoformat(), "source_turn_ids": [1],
            }], "plans": [], "forgetfulness": 1,
        }]}
    elif "BATCH_CARDS" in payload:
        if review:
            return LlmResponse("review", _review("pass"))
        operations = []
        for card in (*payload["BATCH_CARDS"], *payload["CANDIDATE_HISTORICAL_CARDS"]):
            event = card["events"][0]
            operations.append({
                "kind": "add", "event_card_ids": [card["event_card_id"]],
                "source_refs": event["source_refs"], "target_entry_id": None,
                "entry": {"statement": event["statement"], "kind": "event", "actor": "user"},
            })
        refs = [op["source_refs"][0] for op in operations]
        body = {"applications": [{
            "action": "create", "target_topic_id": None, "topic": "读书会",
            "operations": operations, "discussion_source_refs": refs, "reason": "三次共读",
            "topic_identity": {"description": "组织读书会", "source_refs": refs},
            "current_state": {"text": "完成共读", "source_entries": [{"operation_id": 1}]},
        }], "pending_event_card_ids": []}
    elif "WINDOW_TURNS" in payload and "WINDOW_META" not in payload:
        body = {"selection_notes": [], "candidates": []}
    elif "MAX_SEGMENT_BLOCKS" in payload:
        return LlmResponse("segment", _layout(_segment()))
    else:
        return review_response() if review else LlmResponse("daily", output())
    return LlmResponse("stub", json.dumps(body))


async def test_seal_to_publish_in_one_activation(tmp_path, monkeypatch):
    from features.memory.retrieval.identity_reranker import IdentityReranker

    encoder = StubDenseEncoder()
    encoder.aclose = AsyncMock()
    reranker = IdentityReranker()
    reranker.aclose = AsyncMock()
    monkeypatch.setattr("features.memory.vector.qwen_encoder.QwenDenseEncoder", lambda **kwargs: encoder)
    monkeypatch.setattr("features.memory.retrieval.qwen_reranker.QwenReranker", lambda **kwargs: reranker)
    window = replace(facts("w1"), character_id="c1")
    events = [WindowSealedEvent(window)]
    options = dict(
        config=MemoryConfig(_env_file=None, embedding_api_key=SecretStr("stub"),
                            registration_polling_interval=3600, topic_polling_interval=3600),
        api_key=SecretStr("stub"), base_url="https://example.invalid",
        read_window=AsyncMock(return_value=WindowSource("conv", (turn("t1", day=1), turn("t2", day=1)), None)),
        read_profile=AsyncMock(return_value=CharacterProfile("绊", "哥哥", "角色卡", "系统")),
        read_predecessor=AsyncMock(return_value=None), list_pending_events=AsyncMock(side_effect=lambda _: tuple(events)),
        ensure_event=AsyncMock(side_effect=lambda _: events.clear()), defer_event=AsyncMock(),
        list_windows=AsyncMock(return_value=(window,)),
    )
    async with open_sqlite(tmp_path / "db") as db, open_qdrant(tmp_path / "vectors") as client:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        assert not await store.is_window_topic_complete("w1")
        index = QdrantMemoryIndexStore(client, encoder)
        for number in (1, 2):
            day = date(2025, 12, number)
            card = _card(f"old{number}", "读书会", f"筹备{number}", day, f"old-turn{number}", "读书")
            await _insert_card(db, card, day)
            await index.index_event_cards([EventIndexDocument.from_card(card, acquire_date=day, revision=1)])

        async def completed():
            async with db.db_session() as session:
                rows = (await session.scalars(select(MemoryJobRow))).all()
                for row in rows:
                    assert row.state != Phase.FAILED, row.failure_json
                return len(rows) == 4 and all(row.state == Phase.DONE for row in rows)

        async with build_memory_runtime(database=db, qdrant=client, **options) as (_, runtime):
            assert runtime.semantic_search is not None
            generator_factory = runtime.generator_factory
            generator_factory.generation_writer = AsyncMock()
            generator_factory.daily_writer = generator_factory.generation_writer
            generator_factory.generation_writer.write.side_effect = _respond
            generator_factory.review_writer = AsyncMock()
            generator_factory.review_writer.write.side_effect = lambda messages: _respond(messages, True)
            async with runtime.build_dispatcher(polling_interval=3600), runtime.topic_registration_polling_worker(), (
                runtime.registration_polling_worker()
            ):
                await wait_until(completed, timeout=10)
                assert await store.read_published_daily("c1", DAY)
                assert not events
        async with db.db_session() as session:
            topic = (await session.scalars(select(MemoryTopicRow))).one()
            cards = (await session.scalars(select(MemoryEventCardRow))).all()
            assert len(cards) == 3 and all(item.linked_topic_id == topic.topic_id for item in cards)
            delta = (await session.scalars(select(MemoryEventDeltaRow))).one()
            assert delta.settlement_state == "integrated" and delta.settled_topic_id == topic.topic_id
            assert (await session.scalars(select(MemoryDocumentVersionRow).where(
                MemoryDocumentVersionRow.kind == "topic"))).one().revision == topic.current_revision
        assert (await client.count(TOPIC_COLLECTION)).count == 7
        versions = await store.read_topic_versions("c1", ("hot",))
        assert tuple(versions) == (f"{topic.topic_id}:{topic.current_revision}",)
        hits = await index.search_topics([card], versions=versions, config=TopicRecallConfig())
        assert hits[0].hits[0].topic_id == topic.topic_id
        points, _ = await client.scroll(EVENT_COLLECTION)
        assert all("state" not in point.payload and "linked_topic_id" not in point.payload for point in points)
        assert not await store.list_characters_with_pending_event_deltas()
        assert await store.is_window_topic_complete("w1")
        encoder.aclose.assert_awaited()
        reranker.aclose.assert_awaited()


@pytest.mark.parametrize("conflict", ["topic", "card", None])
async def test_publish_update_checks_baselines_and_only_settles_snapshot(tmp_path, conflict, monkeypatch):
    async with open_sqlite(tmp_path / "publication.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        progress = _progress()
        base = progress.review_source.base_topics[0]
        await _insert_topic(db, base.document)
        for card_id in ("card-1", "historical"):
            await _insert_card(db, _card(card_id, "读书会", "确定书目", D2, f"turn-{card_id}", "原话"), D2)
        await _insert_delta(db, delta_id="d", character_id="c1", card_id="card-1",
                            source_job_id="event", created_at=BackendTime.now())
        key = await store.register_topic_job("c1")
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CONSOLIDATE_TOPIC}))
        for delta_id in ("included", "late"):
            await _insert_delta(db, delta_id=delta_id, character_id="c1", card_id="historical",
                                source_job_id=delta_id, created_at=BackendTime.now())
        source = replace(progress.review_source, card_revisions={"card-1": 1, "historical": 1},
                         delta_ids_by_card={"card-1": ("d",), "historical": ("included",)})
        app = replace(progress.applications[0], card_ids=("card-1", "historical"))
        progress = replace(progress, review_source=source, applications=(app,))
        await store.complete_memory_stage(key, job.attempt, progress)
        progress = replace(progress, review_summary="通过")
        for _ in ("review", "segment"):
            await store.complete_memory_stage(key, job.attempt, progress)
        # 先抽中已有正式版本，再抽中可用号码。重复进入索引不能再次抽号。
        draws = iter([0, 41, 41, 6])
        monkeypatch.setattr("features.memory.store.job.reserve_index_revisions.randbelow", lambda _: next(draws))
        progress = await store.reserve_index_revisions(key, job.attempt)
        assert progress.candidate_revisions == {base.topic_id: 42}
        assert await store.reserve_index_revisions(key, job.attempt) == progress
        await store.complete_memory_stage(key, job.attempt, progress)
        async with db.transaction() as session:
            if conflict == "topic":
                (await session.get(MemoryTopicRow, base.topic_id)).content_hash = "changed"
            if conflict == "card":
                (await session.get(MemoryEventCardRow, "historical")).current_revision = 2
        result = await store.complete_memory_stage(key, job.attempt, progress)
        async with db.db_session() as session:
            topic = await session.get(MemoryTopicRow, base.topic_id)
            task = await session.get(MemoryJobRow, key)
            history = await session.get(MemoryEventCardRow, "historical")
            assert (await session.get(MemoryEventDeltaRow, "late")).settlement_state == "pending"
            if conflict:
                assert result == StageCommitResult.SOURCE_CHANGED
                assert task.stage == "generate" and task.state == Phase.READY and task.lease_until is None
                assert topic.current_revision == 1 and history.linked_topic_id is None
                assert (await session.get(MemoryEventDeltaRow, "d")).settlement_state == "pending"
            else:
                assert result == StageCommitResult.COMMITTED
                assert topic.current_revision == 42 and history.linked_topic_id == topic.topic_id
                assert (await session.get(MemoryEventDeltaRow, "included")).settlement_state == "integrated"
                assert task.state == Phase.DONE and task.lease_until is None
                version = await session.get(MemoryDocumentVersionRow, (base.topic_id, 42))
                assert version.parent_revision == 1
        if conflict:
            # 恢复取材基线，模拟相同文档重新生成。废弃的 42 仍须跳过。
            async with db.transaction() as session:
                (await session.get(MemoryTopicRow, base.topic_id)).content_hash = base.content_hash
                (await session.get(MemoryEventCardRow, "historical")).current_revision = 1
            retry = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CONSOLIDATE_TOPIC}))
            # 冲突后重新选卡。原先召回的历史卡也成为本批卡，连同晚到的增量一起取材。
            assert retry.topic_progress.card_ids == ("card-1", "historical")
            assert retry.topic_progress.delta_ids == ("d", "included", "late")
            assert not retry.topic_progress.candidate_revisions
            assert retry.topic_progress.review_source is None and retry.llm_call_progress is None
            retrieval = AsyncMock()
            retrieval.recall_staged_events.return_value = ()
            retrieval.recall_related_topics.return_value = (
                {card_id: (base.topic_id,) for card_id in retry.topic_progress.card_ids},
                {base.topic_id: base},
            )
            processor = TopicInputProcessor(
                store, AsyncMock(return_value=CharacterProfile("绊", "哥哥", "角色卡", "系统")), retrieval=retrieval,
            )
            request = processor.build_topic_request(await processor.prepare_topic(retry))
            assert request.delta_ids_by_card == {"card-1": ("d",), "historical": ("included", "late")}
            application = _apply_operations(request, [_add_entry([1, 2], "确定书目")])
            candidate = replace(retry.topic_progress, review_source=request.review_source(), applications=(application,))
            await store.complete_memory_stage(key, retry.attempt, candidate)
            candidate = replace(candidate, review_summary="通过")
            for _ in ("review", "segment"):
                await store.complete_memory_stage(key, retry.attempt, candidate)
            fresh = await store.reserve_index_revisions(key, retry.attempt)
            assert fresh.candidate_revisions == {base.topic_id: 7}
            for _ in ("index", "activate"):
                assert await store.complete_memory_stage(key, retry.attempt, fresh) == StageCommitResult.COMMITTED
            async with db.db_session() as session:
                assert (await session.get(MemoryTopicRow, base.topic_id)).current_revision == 7
                assert (await session.get(MemoryJobRow, key)).state == Phase.DONE
                for delta_id in ("d", "included", "late"):
                    assert (await session.get(MemoryEventDeltaRow, delta_id)).settlement_state == "integrated"


async def test_index_groups_days_and_only_exposes_published_layout(tmp_path):
    progress = replace(_progress(), review_summary="通过")
    app = progress.applications[0]
    doc = app.document
    old = TopicSegment(D2, "开始", "最初的讨论", doc.current_state)
    tail = TopicSegment(None, "继续", "后续共读")
    app = replace(app, document=replace(doc, segments=(old, tail)))
    snapshot, = TopicIndexDocument.build_batch(
        replace(progress, applications=(app,), candidate_revisions={doc.topic_id: 4})
    )
    blocks = [item for item in snapshot.sections if item.acquire_time == D2]
    assert len(blocks) == 2
    assert all(len(item.entry_ids) == 1 for item in blocks)
    assert blocks[0].section_key != blocks[1].section_key
    assert [item.section_key for item in snapshot.sections if item.section_key.startswith("segment")] == [
        "segment_identity:1", "segment_state:1", "segment_identity:2",
    ]
    async with open_qdrant(tmp_path / "points") as client:
        encoder = StubDenseEncoder()
        index = QdrantMemoryIndexStore(client, encoder)
        stale = replace(snapshot, revision=1)
        await index.index_topics([stale])
        await index.index_topics([snapshot])
        await index.index_topics([snapshot])
        assert (await client.count(TOPIC_COLLECTION)).count == 2 * len(snapshot.sections)
        assert len(encoder.calls) == 1
        points, _ = await client.scroll(TOPIC_COLLECTION, limit=100)
        assert all("active" not in point.payload for point in points)
        key = f"{doc.topic_id}:{snapshot.revision}"
        query = _card("query", "读书会", "共读", D2, "t", "共读")
        config = TopicRecallConfig(fetch_limit=1)
        assert not (await index.search_topics([query], versions=(), config=config))[0].hits
        versions = (key,)
        hits = (await index.search_topics([query], versions=versions, config=config))[0].hits
        assert [(hit.topic_id, hit.revision) for hit in hits] == [(doc.topic_id, snapshot.revision)]

        assert all(p.payload["version_key"] == f"{doc.topic_id}:{p.payload['revision']}" for p in points)
