"""验证事件向量切片、千问编码器、Qdrant 索引写入与 SQLite 原子发布。"""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from contracts.character import CharacterProfile
from contracts.conversation import WindowSource
from features.memory import migrate
from features.memory.config import MemoryConfig
from features.memory.domain.event.card import CardActor, CardEvent, CardPlan, CardState, EventCard, PublishedEventCard
from features.memory.domain.event.delta import EventDeltaKind, EventSettlementState
from features.memory.domain.event.extraction import EventCardResult
from features.memory.domain.event.progress import EventJobProgress
from features.memory.domain.index_representation import EventIndexDocument
from features.memory.domain.job import MemoryTask, MemoryTaskKind, StageCommitResult
from features.memory.domain.registration import MemoryChain, MemoryRegistration
from features.memory.vector.encoder import DenseEncoder
from features.memory.production.event.generator import EventGenerator
from features.memory.production.event.input_processor import EventInputProcessor
from features.memory.memory_processing import MemoryJobExecutor
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.production.event.output_parser import EventOutputParser
from features.memory.vector.qdrant_index_store import EVENT_COLLECTION, QdrantMemoryIndexStore
from features.memory.vector.qwen_encoder import QwenDenseEncoder
from features.memory.store.orm_models import (
    MemoryDocumentVersionRow, MemoryEventCardRow, MemoryEventDeltaRow, MemoryJobRow,
)
from infrastructure.qdrant import open_qdrant
from infrastructure.sqlite import open_sqlite
from shared.errors import PermanentFailure, TemporaryFailure
from shared.jobs import JobFailure, Phase
from shared.llm import LlmResponse
from .test_event_input import _insert_card, make_turn


DAY = date(2026, 8, 12)
KIND = MemoryTaskKind.EXTRACT_EVENTS
KINDS = frozenset({KIND})


class StubDenseEncoder(DenseEncoder):
    """返回确定性小维向量的替身编码器，用于本地临时 Qdrant 测试。"""

    def __init__(self, *, dimension: int = 8, model: str = "stub-embed") -> None:
        self._dimension = dimension
        self._model = model
        self.calls: list[list[str]] = []

    @property
    def model_version(self) -> str:
        return f"{self._model}:{self._dimension}"

    @property
    def dimension(self) -> int:
        return self._dimension

    async def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        batch = list(texts)
        self.calls.append(batch)
        return [self._vector(text) for text in batch]

    async def encode_queries(
        self, texts: Sequence[str], *, instruct: str | None = None,
    ) -> list[list[float]]:
        return await self.encode_documents(texts)

    def _vector(self, text: str) -> list[float]:
        base = float((sum(ord(ch) for ch in text) % 97) + 1) / 100.0
        return [base + index * 0.01 for index in range(self._dimension)]


def test_event_index_document_slices_visible_entries_and_filters_by_delta_kind():
    old_event = CardEvent(
        entry_id="e1", actor=CardActor.USER, statement="旧备份数量120张",
        acquire_time=DAY, source_turn_ids=("t1",), evidence_quotes=("120张",),
    )
    correction = CardEvent(
        entry_id="e2", actor=CardActor.USER, statement="实际备份数量102张",
        acquire_time=DAY, source_turn_ids=("t2",), evidence_quotes=("102张",),
        corrects_entry_id="e1",
    )
    plan = CardPlan(
        entry_id="p1", actor=CardActor.USER, statement="打算补完人物标签",
        acquire_time=DAY, source_turn_ids=("t2",), evidence_quotes=("补标签",),
    )
    card = EventCard(card_id="card-1", character_id="c1", name="相册整理", events=(old_event, correction), plans=(plan,))
    doc = EventIndexDocument.from_card(card, acquire_date=DAY, revision=2)

    keys = [section.section_key for section in doc.sections]
    assert keys == ["card_name", "entry:event:e2", "entry:plan:p1"]
    # 被更正的旧条目不进入正文索引块。
    assert "旧备份数量120张" not in doc.sections[1].text
    assert "实际备份数量102张" in doc.sections[1].text
    assert doc.point_id("card_name", "qwen:1024") == doc.point_id("card_name", "qwen:1024")
    assert doc.point_id("card_name", "qwen:1024") != doc.point_id("card_name", "qwen:512")

    # build_batch 仅收录 CREATE 和 UPDATE，跳过 EVIDENCE_ONLY 和淡忘属性变更。
    published = PublishedEventCard(
        "card-2", 3, card.content_hash(), replace(card, card_id="card-2"), DAY, CardState.LINKED, "topic-1",
    )
    batch = EventIndexDocument.build_batch(
        (
            EventCardResult(card, EventDeltaKind.CREATE, ("e2",)),
            EventCardResult(replace(card, card_id="card-2"), EventDeltaKind.UPDATE, ("p1",)),
            EventCardResult(replace(card, card_id="card-3"), EventDeltaKind.EVIDENCE_ONLY, ("e2",)),
            EventCardResult(replace(card, card_id="card-4"), None, ()),
        ),
        (published,),
        DAY,
        {"card-1": 7, "card-2": 2},
    )
    assert [(item.card_id, item.revision) for item in batch] == [("card-1", 7), ("card-2", 2)]
    assert [doc.payload_for(doc.sections[0], "m")["version_key"] for doc in batch] == ["card-1:7", "card-2:2"]


async def test_qwen_dense_encoder_batches_orders_instruct_and_classifies_errors():
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_payloads.append(body)
        # 故意倒序返回，验证适配器按 index 还原顺序。
        items = [
            {"index": idx, "embedding": [float(idx + 1)] * 4}
            for idx in reversed(range(len(body["input"])))
        ]
        return httpx.Response(200, json={"data": items})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    encoder = QwenDenseEncoder(
        base_url="https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1",
        api_key="test-key", model="qwen3.7-text-embedding", dimension=4, batch_size=2, client=client,
    )
    assert encoder.model_version == "qwen3.7-text-embedding:4"

    docs = await encoder.encode_documents(["a", "b", "c"])
    assert len(docs) == 3 and docs[0] == [1.0, 1.0, 1.0, 1.0] and docs[1] == [2.0, 2.0, 2.0, 2.0]
    assert len(seen_payloads) == 2
    assert seen_payloads[0]["dimensions"] == 4 and seen_payloads[0]["input"] == ["a", "b"]

    await encoder.encode_queries(["相册整理"], instruct="Retrieve same affair")
    assert seen_payloads[-1]["input"] == ["Instruct: Retrieve same affair\nQuery: 相册整理"]
    await client.aclose()

    # 429 → TemporaryFailure，401 → PermanentFailure。
    for status, expected in ((429, TemporaryFailure), (503, TemporaryFailure), (401, PermanentFailure)):
        err_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req, s=status: httpx.Response(s, text="err")))
        err_encoder = QwenDenseEncoder(base_url="https://example.com/v1", api_key="k", dimension=4, client=err_client)
        with pytest.raises(expected):
            await err_encoder.encode_documents(["x"])
        await err_client.aclose()


def test_memory_config_reads_qwen_embedding_aliases(monkeypatch):
    monkeypatch.setenv("QWEN_API_URL", "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1")
    monkeypatch.setenv("QWEN_EMBDING_MODEL", "qwen3.7-text-embedding")
    monkeypatch.setenv("QWEN_RERANK_MODEL", "qwen3.7-text-rerank")
    monkeypatch.setenv("QWEN_API_KEY", "secret-qwen")

    config = MemoryConfig(_env_file=None)
    assert config.embedding_model == "qwen3.7-text-embedding"
    assert config.rerank_model == "qwen3.7-text-rerank"
    assert config.embedding_api_key is not None and config.embedding_api_key.get_secret_value() == "secret-qwen"
    assert config.embedding_dimension == 1024


async def test_qdrant_index_store_writes_idempotent_versioned_points(tmp_path):
    encoder = StubDenseEncoder(dimension=8)
    card_v1 = EventCard(
        card_id="card-1", character_id="c1", name="考研准备",
        events=(CardEvent(
            entry_id="e1", actor=CardActor.USER, statement="决定考研",
            acquire_time=DAY, source_turn_ids=("t1",), evidence_quotes=("要考研",),
        ),),
    )
    doc_v1 = EventIndexDocument.from_card(card_v1, acquire_date=DAY, revision=1)
    doc_v2 = EventIndexDocument.from_card(
        replace(card_v1, events=(*card_v1.events, CardEvent(
            entry_id="e2", actor=CardActor.USER, statement="买了复习资料",
            acquire_time=DAY, source_turn_ids=("t2",), evidence_quotes=("买了书",),
        ))),
        acquire_date=DAY, revision=2,
    )

    async with open_qdrant(tmp_path / "qdrant") as qdrant:
        index_store = QdrantMemoryIndexStore(qdrant, encoder)
        await index_store.index_event_cards((doc_v1,))
        # 同版本重试幂等覆盖相同点，点数保持 2（名称点 + 事件块点）。
        await index_store.index_event_cards((doc_v1,))
        count_v1 = (await qdrant.count(EVENT_COLLECTION, exact=True)).count
        assert count_v1 == 2

        # 升版写入 rev=2 新点，不覆盖 rev=1 点。
        await index_store.index_event_cards((doc_v2,))
        count_v2 = (await qdrant.count(EVENT_COLLECTION, exact=True)).count
        assert count_v2 == 5
        assert len(encoder.calls) == 2
        assert list(encoder.calls[-1]) == [doc_v2.sections[-1].text]

        points = await qdrant.retrieve(
            EVENT_COLLECTION,
            ids=[doc_v2.point_id("card_name", encoder.model_version)],
            with_payload=True, with_vectors=True,
        )
        assert len(points) == 1
        payload = points[0].payload
        assert payload["card_id"] == "card-1" and payload["revision"] == 2
        assert payload["version_key"] == "card-1:2"
        assert not {"state", "pool", "linked_topic_id", "forgetfulness"} & payload.keys()
        # 不把完整事件列表塞进 Qdrant payload。
        assert "events" not in payload and "plans" not in payload


@pytest.mark.parametrize("supplement", [False, True])
async def test_event_index_and_atomic_publication_end_to_end(tmp_path, supplement):
    create_response = LlmResponse("review", json.dumps({
        "selection_notes": [],
        "event_cards": [{
            "card_ref": None, "acquire_date": DAY.isoformat(), "name": "考研准备",
            "events": [{
                "entry_ref": None, "corrects_entry_ref": None, "actor": "user",
                "statement": "决定准备考研", "acquire_time": DAY.isoformat(),
                "occurrence_time": DAY.isoformat(), "source_turn_ids": [1],
            }],
            "plans": [], "forgetfulness": 1,
        }],
    }))
    evidence_response = LlmResponse("review", json.dumps({
        "selection_notes": [],
        "event_cards": [{
            "card_ref": 1, "acquire_date": DAY.isoformat(),
            "events": [{"entry_ref": 1, "source_turn_ids": [1]}],
        }],
    }))
    empty_response = LlmResponse("review", json.dumps({"selection_notes": [], "event_cards": []}))

    sources = {
        "w1": WindowSource("conv1", (make_turn("w1", "t1", 1, DAY, 0),), None),
        "w2": WindowSource("conv1", (make_turn("w2", "t2", 1, DAY, 10),), None),
        "w3": WindowSource("conv1", (make_turn("w3", "t3", 1, DAY, 20),), None),
        "w4": WindowSource("conv1", (make_turn("w4", "t4", 1, DAY, 30),), None),
    }

    async def read_window(window_id: str, character_id: str) -> WindowSource | None:
        return sources.get(window_id)

    encoder = StubDenseEncoder(dimension=8)
    async with open_sqlite(tmp_path / "events.db") as db, open_qdrant(tmp_path / "qdrant") as qdrant:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        index_store = QdrantMemoryIndexStore(qdrant, encoder)
        processor = EventInputProcessor(
            store, AsyncMock(return_value=None), read_window,
            AsyncMock(return_value=CharacterProfile("绊", "哥哥", "角色卡", "系统")),
        )
        writer = AsyncMock()
        review_writer = AsyncMock()
        generator = EventGenerator(
            processor, EventOutputParser(), index_store,
            writer=writer, review_writer=review_writer, append_usage=store.append_memory_usage,
            generation_count=1,
        )
        executor = MemoryJobExecutor(store, {KIND: generator})

        # 1. 新建卡（CREATE）：写向量 + 写正式卡、随机版本、增量与 completed_by。
        t1 = MemoryTask.extract_events(window_id="w1", character_id="c1", acquire_date=DAY)
        await store.register_window_tasks(MemoryRegistration("w1", MemoryChain.EVENT, "c1"), [t1])
        writer.write.return_value = create_response
        review_writer.write.return_value = create_response
        job1 = await store.claim_memory_job(t1.job_id, KINDS)
        await executor.execute(job1)

        assert len(encoder.calls) == 1
        assert (await qdrant.count(EVENT_COLLECTION, exact=True)).count == 2
        async with db.db_session() as session:
            cards = (await session.scalars(select(MemoryEventCardRow))).all()
            deltas = (await session.scalars(select(MemoryEventDeltaRow))).all()
            row1 = await session.get(MemoryJobRow, t1.job_id)
            revision = cards[0].current_revision
            assert revision > 0
            assert len(cards) == 1 and cards[0].state == CardState.STAGED.value
            assert len(deltas) == 1 and deltas[0].delta_kind == EventDeltaKind.CREATE.value
            assert deltas[0].prev_revision is None and deltas[0].next_revision == revision
            assert deltas[0].settlement_state == EventSettlementState.PENDING.value
            assert row1.state == Phase.DONE and row1.completed_by == t1.job_id

        # 2. 仅补证（EVIDENCE_ONLY）：跳过编码和 Qdrant，沿用正文版本，写入前后版本相同的增量并更新正文来源。
        t2 = MemoryTask.extract_events(window_id="w2", character_id="c1", acquire_date=DAY)
        await store.register_window_tasks(MemoryRegistration("w2", MemoryChain.EVENT, "c1"), [t2])
        writer.write.return_value = evidence_response
        review_writer.write.return_value = evidence_response
        job2 = await store.claim_memory_job(t2.job_id, KINDS)
        await executor.execute(job2)

        assert len(encoder.calls) == 1  # 未再次调用编码器。
        assert (await qdrant.count(EVENT_COLLECTION, exact=True)).count == 2
        published_cards = await store.read_same_day_event_cards("c1", DAY)
        assert len(published_cards) == 1 and published_cards[0].revision == revision
        assert published_cards[0].card.events[0].source_turn_ids == ("t1", "t2")
        async with db.db_session() as session:
            deltas = (await session.scalars(
                select(MemoryEventDeltaRow).order_by(MemoryEventDeltaRow.created_at)
            )).all()
            assert len(deltas) == 2
            assert deltas[1].delta_kind == EventDeltaKind.EVIDENCE_ONLY.value
            assert deltas[1].prev_revision == revision and deltas[1].next_revision == revision
            entry_id = deltas[1].changes_json["changed_entry_ids"][0]
            assert deltas[1].changes_json["added_source_turn_ids"] == {entry_id: ["t2"]}

        # 3. 零卡变更补提退避中的前窗：跳过 Qdrant，同时标记两窗 completed_by。
        t3 = MemoryTask.extract_events(window_id="w3", character_id="c1", acquire_date=DAY)
        t4 = MemoryTask.extract_events(window_id="w4", character_id="c1", acquire_date=DAY)
        await store.register_window_tasks(MemoryRegistration("w3", MemoryChain.EVENT, "c1"), [t3])
        await store.register_window_tasks(MemoryRegistration("w4", MemoryChain.EVENT, "c1"), [t4])
        job3 = await store.claim_memory_job(t3.job_id, KINDS)
        await store.fail_memory_job(job3.job_id, job3.attempt, JobFailure.from_exception(TemporaryFailure("backoff")))

        writer.write.return_value = evidence_response if supplement else empty_response
        review_writer.write.return_value = writer.write.return_value
        job4 = await store.claim_memory_job(t4.job_id, KINDS)
        await executor.execute(job4)

        assert len(encoder.calls) == 1  # 零卡未触发编码。
        # 同一个补提任务覆盖两窗，只有实际贡献证据的窗口需要等增量结算。
        assert await store.is_window_topic_complete("w4")
        assert await store.is_window_topic_complete("w3") == (not supplement)
        async with db.db_session() as session:
            row3 = await session.get(MemoryJobRow, t3.job_id)
            row4 = await session.get(MemoryJobRow, t4.job_id)
            assert row3.completed_by == t4.job_id and row4.completed_by == t4.job_id
            assert row4.state == Phase.DONE
            if supplement:
                delta = await session.scalar(select(MemoryEventDeltaRow).where(MemoryEventDeltaRow.source_job_id == t4.job_id))
                assert delta.source_window_id == "w3"
                assert delta.changes_json["source_window_ids"] == ["w3"]
                assert delta.changes_json["added_source_turn_ids"] == {entry_id: ["t3"]}
                assert delta.changes_json["turn_window_ids"] == {"t3": "w3"}


async def test_activate_rejects_stale_base_card_without_writing_delta(tmp_path):
    existing = EventCard(
        card_id="card-1", character_id="c1", name="考研准备",
        events=(CardEvent(
            entry_id="e1", actor=CardActor.USER, statement="决定考研",
            acquire_time=DAY, source_turn_ids=("old-t1",), evidence_quotes=("考研",),
        ),),
    )
    update_response = LlmResponse("review", json.dumps({
        "selection_notes": [],
        "event_cards": [{
            "card_ref": 1, "acquire_date": DAY.isoformat(),
            "events": [{
                "entry_ref": None, "corrects_entry_ref": None, "actor": "user",
                "statement": "买了资料", "acquire_time": DAY.isoformat(),
                "occurrence_time": DAY.isoformat(), "source_turn_ids": [1],
            }],
        }],
    }))

    async with open_sqlite(tmp_path / "conflict.db") as db, open_qdrant(tmp_path / "qdrant") as qdrant:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        await _insert_card(db, existing, DAY)
        task = MemoryTask.extract_events(window_id="w1", character_id="c1", acquire_date=DAY)
        await store.register_window_tasks(MemoryRegistration("w1", MemoryChain.EVENT, "c1"), [task])

        processor = EventInputProcessor(
            store, AsyncMock(return_value=None),
            AsyncMock(return_value=WindowSource("conv1", (make_turn("w1", "t1", 1, DAY),), None)),
            AsyncMock(return_value=CharacterProfile("绊", "哥哥", "角色卡", "系统")),
        )
        index_store = QdrantMemoryIndexStore(qdrant, StubDenseEncoder(dimension=8))
        writer = AsyncMock()
        writer.write.return_value = update_response
        review_writer = AsyncMock()
        review_writer.write.return_value = update_response
        generator = EventGenerator(
            processor, EventOutputParser(), index_store,
            writer=writer, review_writer=review_writer, append_usage=store.append_memory_usage,
            generation_count=1,
        )

        job = await store.claim_memory_job(task.job_id, KINDS)
        from features.memory.domain.execution import MemoryJobExecutionContext
        ctx = MemoryJobExecutionContext(job)
        gen = await generator.generate(ctx)
        assert await store.complete_memory_stage(job.job_id, job.attempt, gen) is StageCommitResult.COMMITTED
        ctx.job = replace(job, stage="review", progress=gen)
        rev = await generator.review(ctx)
        assert await store.complete_memory_stage(job.job_id, job.attempt, rev) is StageCommitResult.COMMITTED
        rev = await store.reserve_index_revisions(job.job_id, job.attempt)
        assert rev.candidate_revisions
        await store.reset_interrupted_memory_jobs()
        job = await store.claim_memory_job(task.job_id, KINDS)
        assert job.progress == rev
        assert await store.reserve_index_revisions(job.job_id, job.attempt) == rev
        ctx.job = job
        indexed = await generator.index(ctx)
        assert await store.complete_memory_stage(job.job_id, job.attempt, indexed) is StageCommitResult.COMMITTED

        # 激活前模拟并发插入一张同日新卡，导致基线失效。
        await _insert_card(db, replace(existing, card_id="card-2", name="另一件事"), DAY)
        assert await store.complete_memory_stage(job.job_id, job.attempt, indexed) is StageCommitResult.SOURCE_CHANGED

        async with db.db_session() as session:
            deltas = (await session.scalars(select(MemoryEventDeltaRow))).all()
            row = await session.get(MemoryJobRow, task.job_id)
            assert deltas == []
            assert row.stage == "generate" and row.state == Phase.READY and row.completed_by is None
