"""用临时快照与本地向量库核对在线检索的版本隔离、精排名额与异常降级。"""

import asyncio
from dataclasses import replace
from datetime import date
from unittest.mock import AsyncMock

import pytest

from contracts.memory import DateFilterKind, SemanticSearchRequest, TopicMemoryDetail

from features.memory import MemorySemanticSearchService, build_memory_snapshot_service, migrate
from features.recall import RecallMaterialReader
from features.memory.domain.index_representation import EventIndexDocument
from features.memory.domain.retrieval import RerankResult, SnapshotIndexVersions, SnapshotVectorHit
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.domain.topic.index_representation import TopicIndexDocument
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import MemoryDocumentVersionRow
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from features.memory.vector.qdrant_index_store import QdrantMemoryIndexStore
from features.memory.vector.qdrant_snapshot_search import QdrantSnapshotSearch
from infrastructure.qdrant import open_qdrant
from infrastructure.sqlite import open_sqlite
from shared.errors import TemporaryFailure

from .test_event_indexing import StubDenseEncoder
from .test_snapshot_fact_recall import _make_event_card, _make_segmented_topic, _ts


async def test_snapshot_search_uses_one_query_and_ranks_each_visible_document_once(tmp_path):
    """同一主题的多个命中只精排一次，旧快照仍能找回后来已绑定的卡。"""
    character = "character_01"
    day = date(2026, 3, 12)
    card = _make_event_card("mic", character, "收音", day, statement="复测收音")
    topic = _make_segmented_topic("interview", character)
    async with open_sqlite(tmp_path / "db") as database, open_qdrant(tmp_path / "vectors") as client:
        await migrate(database)
        async with database.transaction() as session:
            for document_id, kind, document in (("mic", "event", card), ("interview", "topic", topic)):
                session.add(MemoryDocumentVersionRow(
                    document_id=document_id, revision=1, kind=kind, parent_revision=None,
                    content_hash=document.content_hash(), document_json=document.to_json(),
                    format_version=1, created_at=_ts(10),
                ))
            event = MemorySnapshotChange(SnapshotMemoryType.EVENT, "mic", 1, memory_date=day, updated_at=_ts(10))
            old = await SnapshotUpdating(session).run(character, [
                event, MemorySnapshotChange(SnapshotMemoryType.TOPIC, "interview", 1, updated_at=_ts(10)),
            ], _ts(10))
        async with database.transaction() as session:
            current = await SnapshotUpdating(session).run(character, [
                replace(event, linked_topic_id="interview"),
            ], _ts(11))

        encoder = StubDenseEncoder()
        index = QdrantMemoryIndexStore(client, encoder)
        await index.index_event_cards([EventIndexDocument.from_card(card, acquire_date=day, revision=1)])
        snapshot = TopicIndexDocument.from_document(topic, revision=1, pool="hot")
        await index.index_topics([snapshot, replace(snapshot, revision=2)])
        encoder.calls.clear()
        async def fake_rerank(_query, candidates, **_kwargs):
            scores = []
            for idx, candidate in enumerate(candidates):
                if candidate.candidate_id.endswith("event:mic"):
                    scores.append(RerankResult(candidate.candidate_id, 0.8))
                else:
                    scores.append(RerankResult(candidate.candidate_id, 0.95 - idx * 0.01))
            return tuple(sorted(scores, key=lambda item: -item.score))

        reranker = AsyncMock()
        reranker.rerank.side_effect = fake_rerank
        service = MemorySemanticSearchService(
            SQLiteMemoryStore(database), QdrantSnapshotSearch(client, encoder), reranker, rerank_limit=24,
        )
        results = await service.search(SemanticSearchRequest(character, old, "面试"))
        assert encoder.calls == [["面试"]]
        # 在线语义检索按独立条目与独立概览分别精排，精排后按同日取最高分并保留独立概览竞争资格。
        topic_hits = [hit for hit in results if hit.document_id == "interview"]
        topic_day_hits = [hit for hit in topic_hits if not hit.overview_matched]
        event_hits = [hit for hit in results if hit.document_id == "mic"]
        assert len(topic_day_hits) >= 1
        assert all(len(hit.matched_dates) == 1 for hit in topic_day_hits)
        assert len(event_hits) == 1
        assert results[-1].document_id == "mic"
        assert all(hit.revision == 1 for hit in topic_hits)
        candidates = reranker.rerank.await_args.args[1]
        assert len(candidates) >= len(topic_hits) + len(event_hits)
        assert all("隐藏暗号原话" not in item.text for item in candidates)
        reader = build_memory_snapshot_service(database)
        recall = RecallMaterialReader(
            reader.get_snapshot_event_card, reader.get_snapshot_topic, _CharacterCounter(),
        )
        first_day, = await recall.read_materials(character, old, topic_day_hits[0])
        assert first_day.acquire_date == topic_day_hits[0].matched_dates[0]
        event, = await recall.read_materials(character, old, event_hits[0])
        assert "复测收音" in event.content
        assert not event.truncated
        current_results = await service.search(SemanticSearchRequest(character, current, "面试"))
        assert {hit.document_id for hit in current_results} == {"interview"}
        assert not await service.search(SemanticSearchRequest("empty", 0, "面试"))
        assert len(encoder.calls) == 2
        assert reranker.rerank.await_count == 2

        # 日期查询即使需要切换日期口径，也只增加一次编码和一次精排。
        dated = await service.search(SemanticSearchRequest(
            character, old, "面试", start_date=day, end_date=day, date_basis=DateFilterKind.OCCURRENCE,
        ))
        assert any(hit.document_id == "mic" for hit in dated)
        assert not any(hit.overview_matched for hit in dated)
        assert len(encoder.calls) == 3
        assert reranker.rerank.await_count == 3


async def test_cap_before_rerank_and_keep_overview_on_timeout():
    """候选输入先截断，超时沿用粗排。只有描述命中的主题也可返回。"""
    store = AsyncMock()
    topic = _make_segmented_topic("one", "character_01")
    detail = TopicMemoryDetail("one", "character_01", topic.name, 1, _ts(10), topic.to_public_content())
    details_by_id = {
        "one": detail,
        "two": replace(detail, document_id="two"),
        "three": replace(detail, document_id="three"),
    }
    store.read_snapshot_topic_detail.side_effect = lambda _cid, _ver, doc_id: details_by_id[doc_id]
    index = AsyncMock()
    index.search.return_value = tuple(
        SnapshotVectorHit(SnapshotMemoryType.TOPIC, key, 1, section, score)
        for key, section, score in (
            ("one", "topic_state", .99), ("one", "topic_identity", .98),
            ("two", "segment_identity:1", .97), ("three", "topic_name", .96),
        )
    )
    reranker = AsyncMock()
    reranker.rerank.side_effect = TemporaryFailure("超时", error_type="RerankTimeout")
    service = MemorySemanticSearchService(store, index, reranker, rerank_limit=2)
    hits = await service.search(SemanticSearchRequest("character_01", 1, "进展"))
    assert [hit.document_id for hit in hits] == ["one", "two"]
    assert all(hit.overview_matched and not hit.matched_dates for hit in hits)
    assert hits[1].matched_segments == (1,)
    assert len(reranker.rerank.await_args.args[1]) == 2
    assert store.read_snapshot_topic_detail.await_count == 3

    read_topic = AsyncMock(return_value=replace(detail, document_id="two"))
    recall = RecallMaterialReader(AsyncMock(), read_topic, _CharacterCounter())
    overview, = await recall.read_materials("character_01", 1, hits[1])
    assert overview.acquire_date is None and "前期准备" in overview.content


class _CharacterCounter:
    def count(self, text):
        return len(text)

    def find_prefix_end(self, text, max_tokens):
        return min(len(text), max(0, max_tokens))


async def test_long_day_preview_keeps_actual_match_and_preserves_original():
    topic = _make_segmented_topic("one", "character_01").to_public_content()
    matched = topic.entries[1]
    other = replace(topic.entries[0], acquire_time=matched.acquire_time, statement="无关" * 1000)
    detail = TopicMemoryDetail(
        "one", "character_01", topic.topic, 1, _ts(10), replace(topic, entries=(other, matched)),
    )
    from contracts.memory import SemanticMemoryHit, SemanticMemoryKind
    hit = SemanticMemoryHit(
        SemanticMemoryKind.TOPIC, "one", 1, (matched.entry_id,), (matched.acquire_time,), (), False,
    )
    recall = RecallMaterialReader(AsyncMock(), AsyncMock(return_value=detail), _CharacterCounter())
    preview, = await recall.read_materials("character_01", 1, hit)
    assert preview.truncated and len(preview.content) <= 600
    assert matched.statement in preview.content and other.statement not in preview.content
    assert detail.document.entries == (other, matched)


async def test_parallel_search_keeps_successful_route_and_propagates_cancellation():
    """两路互相等待可验证并发，单路故障不清空另一侧。"""
    search = QdrantSnapshotSearch(AsyncMock(), StubDenseEncoder())
    versions = SnapshotIndexVersions(("a:1",), ("b:1",))
    started = asyncio.Event()
    hit = SnapshotVectorHit(SnapshotMemoryType.TOPIC, "b", 1, "topic_state", .9)

    async def query(character, kind, keys, vector, limit, condition):
        if kind is SnapshotMemoryType.EVENT:
            await started.wait()
            raise TimeoutError
        started.set()
        return [hit]

    search._search_collection = query
    request = SemanticSearchRequest("c", 1, "q")
    assert await asyncio.wait_for(search.search(request, versions, limit=2), 2) == (hit,)
    search._search_collection = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await search.search(request, versions, limit=2)
