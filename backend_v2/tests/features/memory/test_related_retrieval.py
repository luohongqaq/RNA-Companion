"""验证事件关联检索、SQLite 回表核对、恒等重排与千问重排适配器。"""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timezone

import httpx
import pytest

from features.memory import migrate
from features.memory.domain.event.card import CardActor, CardEvent, CardState, EventCard
from features.memory.domain.index_representation import EventIndexDocument
from features.memory.domain.event.retrieval import EventRecallConfig
from features.memory.domain.retrieval import RerankCandidate, RerankResult
from features.memory.retrieval.identity_reranker import IdentityReranker
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.vector.qdrant_index_store import QdrantMemoryIndexStore
from features.memory.prompts.event_rerank import DEFAULT_EVENT_RERANK_INSTRUCT
from features.memory.retrieval.qwen_reranker import QwenReranker
from features.memory.retrieval.related_retrieval import RelatedMemoryRetrieval
from features.memory.retrieval.reranker import Reranker
from features.memory.store.orm_models import MemoryEventCardRow
from infrastructure.qdrant import open_qdrant
from infrastructure.sqlite import open_sqlite
from shared.errors import PermanentFailure, TemporaryFailure
from .test_event_indexing import StubDenseEncoder
from .test_event_input import _insert_card


DAY1 = date(2026, 8, 10)
DAY2 = date(2026, 8, 12)


def _make_card(card_id: str, name: str, statement: str, day: date, *, character_id: str = "c1") -> EventCard:
    return EventCard(
        card_id=card_id,
        character_id=character_id,
        name=name,
        events=(CardEvent(
            entry_id=f"{card_id}-e1",
            actor=CardActor.USER,
            statement=statement,
            acquire_time=day,
            source_turn_ids=(f"{card_id}-t1",),
            evidence_quotes=(statement,),
        ),),
    )


async def test_identity_reranker_preserves_dense_order_and_breaks_ties_by_id():
    reranker = IdentityReranker()
    candidates = [
        RerankCandidate("c2", "文本2", 0.8),
        RerankCandidate("c1", "文本1", 0.8),
        RerankCandidate("c3", "文本3", 0.9),
    ]
    results = await reranker.rerank("查询", candidates, top_n=2)
    assert results == (RerankResult("c3", 0.9), RerankResult("c1", 0.8))


async def test_qwen_reranker_resolves_endpoint_sends_instruct_and_classifies_errors():
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((str(request.url), body))
        return httpx.Response(200, json={
            "results": [
                {"index": 1, "relevance_score": 0.96},
                {"index": 0, "relevance_score": 0.62},
            ]
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    reranker = QwenReranker(
        base_url="https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1",
        api_key="test-key",
        model="qwen3.7-text-rerank",
        client=client,
    )
    candidates = [
        RerankCandidate("c1", "桌宠记忆层\n评测竞品", 0.9),
        RerankCandidate("c2", "记忆层\n调试事件卡合并", 0.7),
    ]
    results = await reranker.rerank("桌宠记忆层\n整合长期主题", candidates, top_n=2)
    assert results == (RerankResult("c2", 0.96), RerankResult("c1", 0.62))
    assert seen[0][0] == "https://cn-beijing.maas.qianwenaiapi.com/compatible-api/v1/reranks"
    assert seen[0][1]["instruct"] == DEFAULT_EVENT_RERANK_INSTRUCT
    assert seen[0][1]["top_n"] == 2
    await client.aclose()

    for status, expected in ((429, TemporaryFailure), (503, TemporaryFailure), (401, PermanentFailure)):
        err_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req, s=status: httpx.Response(s, text="err")))
        err_reranker = QwenReranker(base_url="https://example.com/compatible-mode/v1", api_key="k", client=err_client)
        with pytest.raises(expected):
            await err_reranker.rerank("q", candidates, top_n=2)
        await err_client.aclose()


async def test_related_retrieval_filters_orphan_stale_cold_and_linked_cards(tmp_path):
    encoder = StubDenseEncoder(dimension=8)
    query_card = _make_card("q-card", "考研准备", "今天买了数学真题", DAY2)
    # 1. 合法的历史 STAGED 卡（跨日 DAY1，应命中）
    valid_old_v1 = _make_card("hist-valid", "考研准备", "决定今年考研", DAY1)
    valid_old_v2 = _make_card("hist-valid", "考研准备", "决定今年考研并确定目标院校", DAY1)
    # 2. 孤立点（只写进 Qdrant，SQLite 中不存在）
    orphan_card = _make_card("hist-orphan", "考研准备", "未激活草稿", DAY1)
    # 3. 冷池卡（默认只查 HOT 池，应被排除）
    cold_card = _make_card("hist-cold", "考研准备", "很久以前的冷池卡", DAY1)
    # 4. SQLite 中已变更为 LINKED 的卡（仅通过 SQLite 归属进行导航）
    drift_linked = _make_card("hist-drift", "考研准备", "刚关联主题的卡", DAY1)
    # 5. 正式 LINKED 卡（用于 recall_linked_topics 导航）
    linked_a = _make_card("linked-a", "考研准备", "第一天制定考研计划", DAY1)
    linked_b = _make_card("linked-b", "考研复习", "第二天整理考研资料", DAY1)

    async with open_sqlite(tmp_path / "retrieval.db") as db, open_qdrant(tmp_path / "qdrant") as qdrant:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        index_store = QdrantMemoryIndexStore(qdrant, encoder)

        # 写入 SQLite 正式卡（hist-valid 正式版为 rev=2，hist-drift 与 linked-a/b 为 linked）。
        await _insert_card(db, valid_old_v2, DAY1, state="staged", revision=2)
        await _insert_card(db, cold_card, DAY1, state="staged", revision=1)
        await _insert_card(db, drift_linked, DAY1, state="linked", revision=1)
        await _insert_card(db, linked_a, DAY1, state="linked", revision=1)
        await _insert_card(db, linked_b, DAY1, state="linked", revision=1)
        async with db.transaction() as session:
            (await session.get(MemoryEventCardRow, "hist-cold")).pool = "cold"
            for cid, tid in (("hist-drift", "topic-1"), ("linked-a", "topic-1"), ("linked-b", "topic-1")):
                row = await session.get(MemoryEventCardRow, cid)
                row.linked_topic_id = tid

        # 写入 Qdrant：同时塞入 rev=1（旧版）、rev=2（新版）、孤立点、冷池点、状态漂移点与 LINKED 点。
        await index_store.index_event_cards((
            EventIndexDocument.from_card(query_card, acquire_date=DAY2, revision=1),
            EventIndexDocument.from_card(valid_old_v1, acquire_date=DAY1, revision=1),
            EventIndexDocument.from_card(orphan_card, acquire_date=DAY1, revision=1),
            EventIndexDocument.from_card(cold_card, acquire_date=DAY1, revision=1),
            EventIndexDocument.from_card(drift_linked, acquire_date=DAY1, revision=1),
            EventIndexDocument.from_card(linked_a, acquire_date=DAY1, revision=1),
            EventIndexDocument.from_card(linked_b, acquire_date=DAY1, revision=1),
        ))
        # 单独写入 valid_old_v2（同 card_id 另一批次升版）。
        await index_store.index_event_cards((
            EventIndexDocument.from_card(valid_old_v2, acquire_date=DAY1, revision=2),
        ))

        retrieval = RelatedMemoryRetrieval(store, index_store)

        # 1. STAGED 召回：只剩 hist-valid (rev=2)，孤立/旧版/冷池/已变态/自身全被过滤。
        staged_groups = await retrieval.recall_staged_events((query_card,))
        assert len(staged_groups) == 1
        assert len(staged_groups[0].historical_event_cards) == 1
        hit = staged_groups[0].historical_event_cards[0]
        assert hit.record.card_id == "hist-valid"
        assert hit.record.revision == 2
        assert hit.record.state is CardState.STAGED

        # 2. LINKED 导航：linked-a 与 linked-b 合并去重为单个 topic-1。
        nav_groups = await retrieval.recall_linked_topics((query_card,))
        assert len(nav_groups) == 1
        assert [tid for tid, _ in nav_groups[0].topic_scores] == ["topic-1"]


async def test_related_retrieval_delegates_ordering_and_truncation_to_reranker(tmp_path):
    class ReverseReranker(Reranker):
        """按候选 ID 倒序打分的替身重排器，验证重排结果主导最终顺序与截断。"""

        async def rerank(
            self, query: str, candidates: Sequence[RerankCandidate], *, top_n: int, instruct: str | None = None,
        ) -> tuple[RerankResult, ...]:
            ordered = sorted(candidates, key=lambda item: item.candidate_id, reverse=True)
            return tuple(RerankResult(item.candidate_id, 0.99 - idx * 0.1) for idx, item in enumerate(ordered[:top_n]))

    encoder = StubDenseEncoder(dimension=8)
    query_card = _make_card("q-card", "桌宠记忆层", "整合长期主题", DAY2)
    c1 = _make_card("card-a", "记忆层", "调试事件卡合并", DAY1)
    c2 = _make_card("card-b", "日程提醒", "修复重复主题问题", DAY1)
    c3 = _make_card("card-c", "桌宠动画", "调整走路帧率", DAY1)

    async with open_sqlite(tmp_path / "rerank.db") as db, open_qdrant(tmp_path / "qdrant") as qdrant:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        index_store = QdrantMemoryIndexStore(qdrant, encoder)
        for card in (c1, c2, c3):
            await _insert_card(db, card, DAY1, state="staged", revision=1)
        await index_store.index_event_cards(tuple(
            EventIndexDocument.from_card(card, acquire_date=DAY1, revision=1) for card in (c1, c2, c3)
        ))

        retrieval = RelatedMemoryRetrieval(
            store, index_store,
            reranker=ReverseReranker(),
            event_config=EventRecallConfig(rerank_limit=2),
        )
        groups = await retrieval.recall_staged_events((query_card,))
        assert [item.record.card_id for item in groups[0].historical_event_cards] == ["card-c", "card-b"]
        assert groups[0].historical_event_cards[0].rerank_score == pytest.approx(0.99)
        assert groups[0].truncated is True


async def test_recall_related_topics_uses_topic_rerank_instruct_and_limits():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from features.memory.domain.topic.retrieval import (
        LinkedTopicNavigation, TopicRecallConfig, TopicVectorGroup, TopicVectorHit,
    )
    from features.memory.prompts.event_rerank import DEFAULT_EVENT_RERANK_INSTRUCT, DEFAULT_TOPIC_RERANK_INSTRUCT

    assert EventRecallConfig().rerank_limit == 8
    assert TopicRecallConfig().candidate_limit == 20
    assert TopicRecallConfig().limit == 5

    seen_calls: list[tuple[str | None, list[str], int]] = []

    class RecordingReranker(Reranker):
        async def rerank(self, query, candidates, *, top_n, instruct=None):
            seen_calls.append((instruct, [item.text for item in candidates], top_n))
            # 刻意反转顺序，验证最终结果按重排结果而不是稠密分返回。
            ordered = list(reversed(candidates))[:top_n]
            return tuple(RerankResult(item.candidate_id, 0.95 - idx * 0.1) for idx, item in enumerate(ordered))

    query_card = _make_card("q1", "记忆层重构", "完成主题检索重排", DAY2)
    store, index = AsyncMock(), AsyncMock()
    index.search_topics.return_value = (
        TopicVectorGroup("q1", (
            TopicVectorHit("q1", "t1", 1, 0.9),
            TopicVectorHit("q1", "t2", 1, 0.7),
            TopicVectorHit("q1", "t3", 1, 0.5),
        )),
    )
    store.read_topics_by_ids.return_value = {
        tid: SimpleNamespace(
            revision=1, pool="hot",
            document=SimpleNamespace(
                name=f"名称-{tid}",
                identity=SimpleNamespace(description=f"边界-{tid}"),
                current_state=SimpleNamespace(text=f"现状-{tid}"),
            ),
        )
        for tid in ("t1", "t2", "t3")
    }
    retrieval = RelatedMemoryRetrieval(
        store, index, reranker=RecordingReranker(), topic_config=TopicRecallConfig(limit=2),
    )
    retrieval.recall_linked_topics = AsyncMock(return_value=(LinkedTopicNavigation("q1", ()),))
    by_card, kept = await retrieval.recall_related_topics((query_card,))
    assert by_card == {"q1": ("t3", "t2")}
    assert set(kept) == {"t3", "t2"}
    assert len(seen_calls) == 1
    instruct, texts, top_n = seen_calls[0]
    assert instruct == DEFAULT_TOPIC_RERANK_INSTRUCT
    assert top_n == 2
    assert texts[0] == "主题：名称-t1\n边界：边界-t1\n现状：现状-t1"
    assert DEFAULT_EVENT_RERANK_INSTRUCT != DEFAULT_TOPIC_RERANK_INSTRUCT


async def test_qwen_reranker_short_circuits_single_candidate_and_rejects_bad_scores():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": float("nan")}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reranker = QwenReranker(
            base_url="https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1",
            api_key="test-key",
            client=client,
        )
        # 仅 1 条候选时直接短路返回，不发起外部网络请求。
        single = await reranker.rerank("q", [RerankCandidate("only", "doc", 0.77)], top_n=5)
        assert single == (RerankResult("only", 0.77),)
        assert calls == 0

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(empty_handler)) as client:
        reranker = QwenReranker(
            base_url="https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1",
            api_key="test-key",
            client=client,
        )
        with pytest.raises(PermanentFailure) as exc:
            await reranker.rerank(
                "q",
                [RerankCandidate("a", "doc-a", 0.8), RerankCandidate("b", "doc-b", 0.6)],
                top_n=2,
            )
        assert exc.value.error_type == "RerankInvalidResponse"

    def nan_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"results":[{"index":0,"relevance_score":"NaN"}]}',
                              headers={"Content-Type": "application/json"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(nan_handler)) as client:
        reranker = QwenReranker(
            base_url="https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1",
            api_key="test-key",
            client=client,
        )
        with pytest.raises(PermanentFailure) as exc:
            await reranker.rerank(
                "q",
                [RerankCandidate("a", "doc-a", 0.8), RerankCandidate("b", "doc-b", 0.6)],
                top_n=2,
            )
        assert exc.value.error_type == "RerankInvalidResponse"


async def test_related_retrieval_degrades_on_temporary_failure_and_propagates_permanent(caplog):
    import logging
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from features.memory.domain.event.card import CardState
    from features.memory.domain.event.retrieval import EventVectorGroup, EventVectorHit, StoredEventCardRecord
    from features.memory.domain.topic.retrieval import (
        LinkedTopicNavigation, TopicRecallConfig, TopicVectorGroup, TopicVectorHit,
    )

    class FailingReranker(Reranker):
        def __init__(self, error: Exception) -> None:
            self._error = error

        async def rerank(self, query, candidates, *, top_n, instruct=None):
            raise self._error

    q_card = _make_card("q1", "记忆层重构", "完成精排降级", DAY2)
    c1 = _make_card("c1", "记忆层", "事件一", DAY1)
    c2 = _make_card("c2", "桌宠", "事件二", DAY1)
    c3 = _make_card("c3", "日记", "事件三", DAY1)

    store, index = AsyncMock(), AsyncMock()
    index.search_event_cards.return_value = (
        EventVectorGroup("q1", (
            EventVectorHit("q1", "c2", 1, 0.92),
            EventVectorHit("q1", "c1", 1, 0.75),
            EventVectorHit("q1", "c3", 1, 0.60),
        )),
    )
    store.read_event_cards_by_ids.return_value = {
        c.card_id: StoredEventCardRecord(c.card_id, c.character_id, 1, c.content_hash(), CardState.STAGED, None, DAY1, c)
        for c in (c1, c2, c3)
    }
    index.search_topics.return_value = (
        TopicVectorGroup("q1", (
            TopicVectorHit("q1", "t1", 1, 0.65),
            TopicVectorHit("q1", "t2", 1, 0.88),
            TopicVectorHit("q1", "t3", 1, 0.50),
        )),
    )
    store.read_topics_by_ids.return_value = {
        tid: SimpleNamespace(
            revision=1, pool="hot",
            document=SimpleNamespace(
                name=f"名称-{tid}",
                identity=SimpleNamespace(description=f"边界-{tid}"),
                current_state=SimpleNamespace(text=f"现状-{tid}"),
            ),
        )
        for tid in ("t1", "t2", "t3")
    }

    # 1. TemporaryFailure：Event 与 Topic 均自动降级回稠密分排序并打 warning 日志。
    degraded_retrieval = RelatedMemoryRetrieval(
        store, index,
        reranker=FailingReranker(TemporaryFailure("重排超时", error_type="RerankTimeout")),
        event_config=EventRecallConfig(rerank_limit=2),
        topic_config=TopicRecallConfig(limit=2),
    )
    degraded_retrieval.recall_linked_topics = AsyncMock(return_value=(LinkedTopicNavigation("q1", ()),))
    with caplog.at_level(logging.WARNING, logger="rna_companion.memory.retrieval"):
        event_groups = await degraded_retrieval.recall_staged_events((q_card,))
        by_card, kept = await degraded_retrieval.recall_related_topics((q_card,))

    assert [item.record.card_id for item in event_groups[0].historical_event_cards] == ["c2", "c1"]
    assert event_groups[0].historical_event_cards[0].rerank_score == pytest.approx(0.92)
    assert by_card == {"q1": ("t2", "t1")}
    assert set(kept) == {"t2", "t1"}
    messages = [rec.getMessage() for rec in caplog.records]
    assert any("memory.rerank_degraded kind=event" in msg and "error_type=RerankTimeout" in msg for msg in messages)
    assert any("memory.rerank_degraded kind=topic" in msg and "error_type=RerankTimeout" in msg for msg in messages)

    # 2. PermanentFailure（如 401 鉴权失败）：不吞掉，继续向上抛出。
    broken_retrieval = RelatedMemoryRetrieval(
        store, index,
        reranker=FailingReranker(PermanentFailure("鉴权失败", error_type="RerankRequestRejected")),
    )
    broken_retrieval.recall_linked_topics = AsyncMock(return_value=(LinkedTopicNavigation("q1", ()),))
    with pytest.raises(PermanentFailure):
        await broken_retrieval.recall_staged_events((q_card,))
    with pytest.raises(PermanentFailure):
        await broken_retrieval.recall_related_topics((q_card,))
