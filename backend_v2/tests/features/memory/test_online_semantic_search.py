from dataclasses import replace
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock

import pytest
from qdrant_client import AsyncQdrantClient, models

from contracts.memory import (
    DateFilterKind,
    EventCardEntryView,
    EventCardMemoryContent,
    EventCardMemoryDetail,
    SemanticMemoryHit,
    SemanticMemoryKind,
    SemanticSearchRequest,
    TopicCurrentStateView,
    TopicEntryView,
    TopicMemoryContent,
    TopicMemoryDetail,
    TopicSegmentView,
)
from features.memory.domain.retrieval import (
    RerankCandidate,
    RerankResult,
    SnapshotIndexVersions,
    SnapshotVectorHit,
)
from features.memory.domain.snapshot import SnapshotMemoryType
from features.memory.memory_semantic_search_service import MemorySemanticSearchService
from features.memory.retrieval.reranker import Reranker
from features.memory.vector.encoder import DenseEncoder
from features.memory.vector.qdrant_index_store import TOPIC_COLLECTION
from features.memory.vector.qdrant_snapshot_search import QdrantSnapshotSearch
from features.memory.vector.snapshot_search import SnapshotSearch
from shared.allocation import TwoRoundAllocator
from shared.errors import InvalidInputError, TemporaryFailure


_NOW = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)


def _make_event_detail(
    card_id: str,
    title: str,
    acquire_date: date,
    entries: tuple[tuple[str, str], ...],
    revision: int = 1,
) -> EventCardMemoryDetail:
    return EventCardMemoryDetail(
        document_id=card_id,
        character_id="character_01",
        title=title,
        acquire_date=acquire_date,
        revision=revision,
        updated_at=_NOW,
        document=EventCardMemoryContent(
            name=title,
            acquire_date=acquire_date,
            entries=tuple(
                EventCardEntryView(
                    entry_id=entry_id,
                    kind="event",
                    actor="user",
                    statement=statement,
                    acquire_time=acquire_date,
                )
                for entry_id, statement in entries
            ),
        ),
    )


def _make_topic_detail(
    topic_id: str,
    title: str,
    entries: tuple[tuple[str, date, str], ...],
    *,
    revision: int = 1,
    segments: tuple[TopicSegmentView, ...] = (),
) -> TopicMemoryDetail:
    return TopicMemoryDetail(
        document_id=topic_id,
        character_id="character_01",
        title=title,
        revision=revision,
        updated_at=_NOW,
        document=TopicMemoryContent(
            topic=title,
            topic_identity=f"{title} 总体背景",
            current_state=TopicCurrentStateView(text=f"{title} 当前进展", source_entry_ids=()),
            entries=tuple(
                TopicEntryView(
                    entry_id=entry_id,
                    kind="event",
                    actor="user",
                    statement=statement,
                    acquire_time=acquire_date,
                )
                for entry_id, acquire_date, statement in entries
            ),
            segments=segments,
        ),
    )


class _StubSnapshotSearch(SnapshotSearch):
    def __init__(self, hits: tuple[SnapshotVectorHit, ...]) -> None:
        self._hits = hits
        self.last_limit: int | None = None

    async def search(
        self, request: SemanticSearchRequest, versions: SnapshotIndexVersions, *, limit: int,
    ) -> tuple[SnapshotVectorHit, ...]:
        self.last_limit = limit
        return self._hits


class _StubReranker(Reranker):
    def __init__(self, score_by_substring: dict[str, float], *, fail: bool = False) -> None:
        self._score_by_substring = score_by_substring
        self._fail = fail
        self.received_candidates: list[RerankCandidate] = []

    async def rerank(
        self, query: str, candidates: list[RerankCandidate], *, top_n: int, instruct: str | None = None,
    ) -> tuple[RerankResult, ...]:
        self.received_candidates = list(candidates)
        if self._fail:
            raise TemporaryFailure("rerank unavailable", error_type="RerankTimeout")
        results: list[RerankResult] = []
        for candidate in candidates:
            score = candidate.dense_score
            for marker, custom_score in self._score_by_substring.items():
                if marker in candidate.text:
                    score = custom_score
                    break
            results.append(RerankResult(candidate.candidate_id, score))
        results.sort(key=lambda item: -item.score)
        return tuple(results[:top_n])


class _StubEncoder(DenseEncoder):
    model_version = "stub-emb:4"
    dimension = 4

    async def encode_documents(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    async def encode_queries(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


def test_two_round_allocator_balances_breadth_and_depth() -> None:
    items = [
        ("A1", "A"),
        ("A2", "A"),
        ("A3", "A"),
        ("A4", "A"),
        ("B1", "B"),
        ("C1", "C"),
        ("A5", "A"),
        ("D1", "D"),
        ("B2", "B"),
        ("E1", "E"),
        ("F1", "F"),
        ("G1", "G"),
    ]
    selected = TwoRoundAllocator.allocate(
        items,
        group_key=lambda item: item[1],
        limit=8,
        distinct_target=6,
    )
    assert [name for name, _ in selected] == ["A1", "A2", "A3", "B1", "C1", "D1", "E1", "F1"]


def test_two_round_allocator_fills_single_group_in_second_round() -> None:
    items = [("A1", "A"), ("A2", "A"), ("A3", "A"), ("A4", "A")]
    selected = TwoRoundAllocator.allocate(
        items,
        group_key=lambda item: item[1],
        limit=3,
        distinct_target=10,
    )
    assert [name for name, _ in selected] == ["A1", "A2", "A3"]


def test_two_round_allocator_respects_budget_and_skips_oversized_for_next_page() -> None:
    # (名称, 文档分组, Token 成本)
    items = [
        ("A1", "A", 400),
        ("B1", "B", 500),
        ("C1", "C", 250),
        ("A2", "A", 200),
        ("D1", "D", 100),
    ]
    page_1 = TwoRoundAllocator.allocate(
        items,
        group_key=lambda item: item[1],
        limit=5,
        distinct_target=3,
        cost_fn=lambda item: item[2],
        budget=700,
    )
    # 第一轮选 A1(400), 跳过 B1(500 > 剩余300), 选 C1(250, 剩50), D1(100 > 50)跳过；第二轮也放不下。
    assert [name for name, _, _ in page_1] == ["A1", "C1"]

    shown = {name for name, _, _ in page_1}
    remaining = [item for item in items if item[0] not in shown]
    page_2 = TwoRoundAllocator.allocate(
        remaining,
        group_key=lambda item: item[1],
        limit=5,
        distinct_target=3,
        cost_fn=lambda item: item[2],
        budget=700,
    )
    assert [name for name, _, _ in page_2] == ["B1", "A2"]


def test_two_round_allocator_validates_arguments() -> None:
    with pytest.raises(ValueError):
        TwoRoundAllocator.allocate([1], group_key=lambda x: x, limit=0, distinct_target=1)
    with pytest.raises(ValueError):
        TwoRoundAllocator.allocate([1], group_key=lambda x: x, limit=1, distinct_target=-1)
    with pytest.raises(ValueError):
        TwoRoundAllocator.allocate([1], group_key=lambda x: x, limit=1, distinct_target=1, budget=100)
    with pytest.raises(ValueError):
        TwoRoundAllocator.allocate(
            [1], group_key=lambda x: x, limit=1, distinct_target=1, cost_fn=lambda _: 1, budget=0,
        )


@pytest.mark.asyncio
async def test_semantic_search_reranks_each_entry_independently_and_takes_max_per_day() -> None:
    topic_a = _make_topic_detail(
        "topic_a",
        "桌宠项目",
        entries=(
            ("entry_a_d1_1", date(2026, 9, 1), "顺带买了咖啡"),
            ("entry_a_d1_2", date(2026, 9, 1), "桌宠架构定型"),
            ("entry_a_d1_3", date(2026, 9, 1), "确定记忆层接口"),
            ("entry_a_d1_4", date(2026, 9, 1), "第四条超出单日上限"),
            ("entry_a_d2", date(2026, 9, 5), "桌宠接入记忆模块"),
        ),
        revision=3,
    )
    topic_b = _make_topic_detail(
        "topic_b",
        "考研规划",
        entries=(("entry_b_d1", date(2026, 8, 20), "决定报考方向"),),
        revision=2,
        segments=(
            TopicSegmentView(
                cut_end_date=date(2026, 8, 25),
                segment_title="第一阶段",
                topic_identity="择校调研",
                current_state=TopicCurrentStateView(text="调研完成", source_entry_ids=()),
            ),
            TopicSegmentView(
                cut_end_date=None,
                segment_title="第二阶段",
                topic_identity="复习备考",
                current_state=TopicCurrentStateView(text="刷题中", source_entry_ids=()),
            ),
        ),
    )
    card_c = _make_event_detail(
        "card_c",
        "显示器采购",
        date(2026, 9, 3),
        entries=(("entry_c_1", "买了 4K 显示器"),),
        revision=1,
    )

    # topic_a 在 2026-09-01 命中 4 条，单日最多取粗排前 3 条作为独立条目候选进精排（不含第 4 条），
    # 精排后按同日取最高分归并，即使粗排第一条“顺带买了咖啡”得分低，同日仍按高分条目 0.95 胜出。
    raw_hits = (
        SnapshotVectorHit(SnapshotMemoryType.TOPIC, "topic_a", 3, "topic_entry:entry_a_d1_1", 0.93, ("entry_a_d1_1",)),
        SnapshotVectorHit(SnapshotMemoryType.TOPIC, "topic_a", 3, "topic_entry:entry_a_d1_2", 0.92, ("entry_a_d1_2",)),
        SnapshotVectorHit(SnapshotMemoryType.TOPIC, "topic_a", 3, "topic_entry:entry_a_d1_3", 0.91, ("entry_a_d1_3",)),
        SnapshotVectorHit(SnapshotMemoryType.TOPIC, "topic_a", 3, "topic_entry:entry_a_d1_4", 0.90, ("entry_a_d1_4",)),
        SnapshotVectorHit(SnapshotMemoryType.TOPIC, "topic_a", 3, "topic_entry:entry_a_d2", 0.89, ("entry_a_d2",)),
        SnapshotVectorHit(SnapshotMemoryType.TOPIC, "topic_a", 3, "topic_identity", 0.88, ()),
        SnapshotVectorHit(SnapshotMemoryType.EVENT, "card_c", 1, "card_entry:entry_c_1", 0.70, ("entry_c_1",)),
        SnapshotVectorHit(SnapshotMemoryType.TOPIC, "topic_b", 2, "segment_state:2", 0.65, ()),
    )

    store = AsyncMock()
    store.read_snapshot_index_versions.return_value = SnapshotIndexVersions(
        events=("card_c:1",), topics=("topic_a:3", "topic_b:2"),
    )
    store.read_snapshot_event_card_detail.return_value = card_c
    store.read_snapshot_topic_detail.side_effect = (
        lambda _cid, _ver, topic_id: topic_a if topic_id == "topic_a" else topic_b
    )

    reranker = _StubReranker({
        "顺带买了咖啡": 0.05,
        "桌宠架构定型": 0.95,
        "确定记忆层接口": 0.50,
        "买了 4K 显示器": 0.85,
        "桌宠接入记忆模块": 0.78,
        "桌宠项目 总体背景": 0.72,
        "刷题中": 0.60,
    })
    service = MemorySemanticSearchService(
        store,
        _StubSnapshotSearch(raw_hits),
        reranker,
        rerank_limit=10,
        distinct_target=3,
    )

    hits = await service.search(SemanticSearchRequest("character_01", 4, "桌宠进展与显示器"))

    # 独立条目分别送入精排（不含第 4 条），且同主题概览也保留竞争资格。
    assert len(reranker.received_candidates) == 7
    assert all("第四条超出单日上限" not in c.text for c in reranker.received_candidates)
    # 09-01 的低分噪声条目(0.05) 被过滤，归并后保留高分条目顺序并按 0.95 排在首位。
    assert hits == (
        SemanticMemoryHit(
            kind=SemanticMemoryKind.TOPIC,
            document_id="topic_a",
            revision=3,
            matched_entry_ids=("entry_a_d1_2", "entry_a_d1_3"),
            matched_dates=(date(2026, 9, 1),),
            matched_segments=(),
            overview_matched=False,
        ),
        SemanticMemoryHit(
            kind=SemanticMemoryKind.EVENT,
            document_id="card_c",
            revision=1,
            matched_entry_ids=("entry_c_1",),
            matched_dates=(date(2026, 9, 3),),
            matched_segments=(),
            overview_matched=False,
        ),
        SemanticMemoryHit(
            kind=SemanticMemoryKind.TOPIC,
            document_id="topic_a",
            revision=3,
            matched_entry_ids=("entry_a_d2",),
            matched_dates=(date(2026, 9, 5),),
            matched_segments=(),
            overview_matched=False,
        ),
        SemanticMemoryHit(
            kind=SemanticMemoryKind.TOPIC,
            document_id="topic_a",
            revision=3,
            matched_entry_ids=(),
            matched_dates=(),
            matched_segments=(),
            overview_matched=True,
        ),
        SemanticMemoryHit(
            kind=SemanticMemoryKind.TOPIC,
            document_id="topic_b",
            revision=2,
            matched_entry_ids=(),
            matched_dates=(),
            matched_segments=(2,),
            overview_matched=True,
        ),
    )


@pytest.mark.asyncio
async def test_semantic_search_keeps_overview_competition_and_degrades_on_rerank_failure() -> None:
    topic_a = _make_topic_detail(
        "topic_a",
        "桌宠项目",
        entries=(("entry_a_1", date(2026, 9, 1), "桌宠架构定型"),),
        revision=2,
    )
    raw_hits = (
        SnapshotVectorHit(SnapshotMemoryType.TOPIC, "topic_a", 2, "topic_state", 0.92, ()),
        SnapshotVectorHit(SnapshotMemoryType.TOPIC, "topic_a", 2, "topic_entry:entry_a_1", 0.80, ("entry_a_1",)),
    )
    store = AsyncMock()
    store.read_snapshot_index_versions.return_value = SnapshotIndexVersions(events=(), topics=("topic_a:2",))
    store.read_snapshot_topic_detail.return_value = topic_a

    service = MemorySemanticSearchService(
        store,
        _StubSnapshotSearch(raw_hits),
        _StubReranker({}, fail=True),
    )
    hits = await service.search(SemanticSearchRequest("character_01", 2, "桌宠"))

    # 精排失败降级使用粗排分；同主题概览保留竞争资格，按 0.92 排在日块 0.80 之前。
    assert len(hits) == 2
    assert hits[0].document_id == "topic_a"
    assert hits[0].overview_matched is True
    assert hits[1].document_id == "topic_a"
    assert hits[1].matched_dates == (date(2026, 9, 1),)
    assert hits[1].overview_matched is False


@pytest.mark.asyncio
async def test_semantic_search_pushes_down_kinds_and_filters_date_before_rerank() -> None:
    """指定 kinds 和日期范围时，先下推类型裁剪版本白名单并在精排前过滤日期，避免无关月份占满精排名额。"""
    card_mar = _make_event_detail(
        "card_mar", "三月停电", date(2026, 3, 12), entries=(("e_mar", "三月停电排查"),),
    )
    card_apr = _make_event_detail(
        "card_apr", "四月停电", date(2026, 4, 12), entries=(("e_apr", "四月停电排查"),),
    )
    raw_hits = (
        SnapshotVectorHit(SnapshotMemoryType.EVENT, "card_apr", 1, "card_entry:e_apr", 0.99, ("e_apr",)),
        SnapshotVectorHit(SnapshotMemoryType.EVENT, "card_mar", 1, "card_entry:e_mar", 0.70, ("e_mar",)),
    )
    store = AsyncMock()
    store.read_snapshot_index_versions.return_value = SnapshotIndexVersions(
        events=("card_apr:1", "card_mar:1"), topics=("topic_ignored:1",),
    )
    store.read_snapshot_event_card_detail.side_effect = (
        lambda _cid, _ver, doc_id: card_mar if doc_id == "card_mar" else card_apr
    )

    recorded_versions: list[SnapshotIndexVersions] = []

    class _RecordingSearch(SnapshotSearch):
        async def search(self, request, versions, *, limit):
            recorded_versions.append(versions)
            return raw_hits

    reranker = _StubReranker({"三月停电排查": 0.90})
    service = MemorySemanticSearchService(store, _RecordingSearch(), reranker, rerank_limit=1)
    request = SemanticSearchRequest(
        "character_01",
        5,
        "停电",
        kinds=(SemanticMemoryKind.EVENT,),
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 31),
    )
    hits = await service.search(request)

    # kinds 下推后 topics 版本白名单为空，且即使 rerank_limit=1，四月卡片已在精排前剔除，三月卡片成功胜出。
    assert recorded_versions[0].topics == ()
    assert len(reranker.received_candidates) == 1
    assert "三月停电" in reranker.received_candidates[0].text
    assert [hit.document_id for hit in hits] == ["card_mar"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [SnapshotMemoryType.EVENT, SnapshotMemoryType.TOPIC])
async def test_occurrence_must_belong_to_matched_entry(kind):
    """同卡或同日块的另一条记录不能替命中条目满足发生日条件。"""
    acquired = date(2026, 3, 20)
    interview = date(2026, 3, 10)
    revision_day = date(2026, 3, 15)
    store = AsyncMock()
    store.read_snapshot_index_versions.return_value = SnapshotIndexVersions(events=("doc:1",), topics=("doc:1",))
    if kind is SnapshotMemoryType.EVENT:
        detail = _make_event_detail("doc", "近况", acquired, (("a", "面试"), ("b", "改论文")))
        reader = store.read_snapshot_event_card_detail
    else:
        detail = _make_topic_detail("doc", "近况", (("a", acquired, "面试"), ("b", acquired, "改论文")))
        reader = store.read_snapshot_topic_detail
    entries = tuple(
        replace(entry, occurrence_time=day)
        for entry, day in zip(detail.document.entries, (interview, revision_day), strict=True)
    )
    reader.return_value = replace(detail, document=replace(detail.document, entries=entries))
    hit = SnapshotVectorHit(kind, "doc", 1, "entry:event:b", 0.95, ("b",))
    service = MemorySemanticSearchService(store, _StubSnapshotSearch((hit,)), None)
    request = SemanticSearchRequest(
        "character_01", 1, "改论文", start_date=interview, end_date=interview,
        date_basis=DateFilterKind.OCCURRENCE,
    )
    assert await service.search(request) == ()
    matched, = await service.search(replace(request, start_date=revision_day, end_date=revision_day))
    assert matched.matched_entry_ids == ("b",)


@pytest.mark.asyncio
async def test_occurrence_filter_precedes_card_entry_limit():
    """前三条粗排命中均不在目标日期时，第四条仍能参与精排。"""
    store = AsyncMock()
    store.read_snapshot_index_versions.return_value = SnapshotIndexVersions(events=("doc:1",), topics=())
    target = date(2026, 3, 10)
    detail = _make_event_detail("doc", "近况", date(2026, 3, 20), tuple(
        (str(index), f"记录{index}") for index in range(4)
    ))
    entries = list(detail.document.entries)
    entries[-1] = replace(entries[-1], occurrence_time=target)
    store.read_snapshot_event_card_detail.return_value = replace(
        detail, document=replace(detail.document, entries=tuple(entries)),
    )
    hits = tuple(
        SnapshotVectorHit(SnapshotMemoryType.EVENT, "doc", 1, f"entry:{index}", 0.99 - index / 10, (str(index),))
        for index in range(4)
    )
    service = MemorySemanticSearchService(store, _StubSnapshotSearch(hits), None)
    matched, = await service.search(SemanticSearchRequest(
        "character_01", 1, "近况", start_date=target, end_date=target, date_basis=DateFilterKind.OCCURRENCE,
    ))
    assert matched.matched_entry_ids == ("3",)


@pytest.mark.asyncio
async def test_semantic_search_rejects_blank_query() -> None:
    service = MemorySemanticSearchService(AsyncMock(), _StubSnapshotSearch(()), None)
    with pytest.raises(InvalidInputError):
        await service.search(SemanticSearchRequest("character_01", 1, "   "))


@pytest.mark.asyncio
async def test_qdrant_snapshot_search_groups_by_document_and_handles_missing_collection() -> None:
    client = AsyncQdrantClient(":memory:")
    try:
        search = QdrantSnapshotSearch(client, _StubEncoder())

        # 集合尚未创建时应安静返回空元组。
        empty_hits = await search.search(
            SemanticSearchRequest("character_01", 1, "桌宠"),
            SnapshotIndexVersions(events=("card_1:1",), topics=("topic_1:1",)),
            limit=5,
        )
        assert empty_hits == ()

        # 写入一个大主题（10 个点）和一个小主题（1 个点），验证 query_points_groups 不会挤占小主题名额。
        await client.create_collection(
            TOPIC_COLLECTION,
            vectors_config={"dense": models.VectorParams(size=4, distance=models.Distance.COSINE)},
        )
        points: list[models.PointStruct] = []
        for idx in range(10):
            points.append(
                models.PointStruct(
                    id=idx + 1,
                    vector={"dense": [1.0, 0.0, 0.0, 0.0]},
                    payload={
                        "character_id": "character_01",
                        "kind": SnapshotMemoryType.TOPIC.value,
                        "model_version": "stub-emb:4",
                        "version_key": "topic_big:1",
                        "topic_id": "topic_big",
                        "revision": 1,
                        "section_key": f"topic_entry:e_{idx}",
                        "entry_ids": [f"e_{idx}"],
                        "acquire_day": date(2026, 4, 1).toordinal(),
                    },
                )
            )
        points.append(
            models.PointStruct(
                id=100,
                vector={"dense": [0.9, 0.4, 0.0, 0.0]},
                payload={
                    "character_id": "character_01",
                    "kind": SnapshotMemoryType.TOPIC.value,
                    "model_version": "stub-emb:4",
                    "version_key": "topic_small:1",
                    "topic_id": "topic_small",
                    "revision": 1,
                    "section_key": "topic_entry:e_small",
                    "entry_ids": ["e_small"],
                    "acquire_day": date(2026, 3, 1).toordinal(),
                    "occurrence_day": [date(2026, 2, 1).toordinal()],
                },
            )
        )
        # 另一个不可见版本，应被 version_key 过滤掉。
        points.append(
            models.PointStruct(
                id=101,
                vector={"dense": [1.0, 0.0, 0.0, 0.0]},
                payload={
                    "character_id": "character_01",
                    "kind": SnapshotMemoryType.TOPIC.value,
                    "model_version": "stub-emb:4",
                    "version_key": "topic_future:2",
                    "topic_id": "topic_future",
                    "revision": 2,
                    "section_key": "topic_entry:e_future",
                    "entry_ids": ["e_future"],
                },
            )
        )
        await client.upsert(TOPIC_COLLECTION, points=points)

        versions = SnapshotIndexVersions(events=(), topics=("topic_big:1", "topic_small:1"))
        request = SemanticSearchRequest("character_01", 1, "桌宠")
        hits = await search.search(request, versions, limit=2)
        topic_ids = {hit.document_id for hit in hits}
        assert topic_ids == {"topic_big", "topic_small"}
        # topic_big 组内最多保留 DEFAULT_ONLINE_TOPIC_GROUP_SIZE=8 个点，不会全部 10 个点都挤出来。
        assert sum(1 for hit in hits if hit.document_id == "topic_big") == 8
        assert sum(1 for hit in hits if hit.document_id == "topic_small") == 1

        # 大主题分数更高，但不允许挤掉区间内唯一的小主题。
        march = date(2026, 3, 1)
        dated = replace(request, end_date=march)
        hit, = await search.search(dated, versions, limit=1)
        assert hit.document_id == "topic_small"
        occurred = replace(request, date_basis=DateFilterKind.OCCURRENCE, end_date=date(2026, 2, 1))
        hit, = await search.search(occurred, versions, limit=1)
        assert hit.document_id == "topic_small"
        fallback = replace(occurred, start_date=march, end_date=march)
        hit, = await search.search(fallback, versions, limit=1)
        assert hit.document_id == "topic_small"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_online_semantic_search_filters_below_min_rerank_score_and_preserves_fallback() -> None:
    """精排分数低于 0.2 的无关候选会被过滤，精排临时故障回退粗排时不受精排阈值误杀。"""
    card_high = _make_event_detail("card_high", "本地部署模型", date(2026, 8, 5), entries=(("e1", "测试本地模型不如 API"),))
    card_low = _make_event_detail("card_low", "脱发", date(2026, 8, 9), entries=(("e2", "担心脱发"),))
    raw_hits = (
        SnapshotVectorHit(SnapshotMemoryType.EVENT, "card_high", 1, "card_entry:e1", 0.15, ("e1",)),
        SnapshotVectorHit(SnapshotMemoryType.EVENT, "card_low", 1, "card_entry:e2", 0.12, ("e2",)),
    )
    store = AsyncMock()
    store.read_snapshot_index_versions.return_value = SnapshotIndexVersions(
        events=("card_high:1", "card_low:1"), topics=(),
    )
    store.read_snapshot_event_card_detail.side_effect = (
        lambda _cid, _ver, doc_id: card_high if doc_id == "card_high" else card_low
    )

    # 1. 正常精排：仅保留 >= 0.2 的候选，低于 0.2 的噪声直接剔除。
    reranker = _StubReranker({"测试本地模型不如 API": 0.72, "担心脱发": 0.12})
    service = MemorySemanticSearchService(store, _StubSnapshotSearch(raw_hits), reranker)
    request = SemanticSearchRequest("character_01", 1, "本地部署模型")
    hits = await service.search(request)
    assert [hit.document_id for hit in hits] == ["card_high"]

    # 2. 全部低于 0.2 时返回空元组。
    noise_reranker = _StubReranker({"测试本地模型不如 API": 0.11, "担心脱发": 0.08})
    noise_service = MemorySemanticSearchService(store, _StubSnapshotSearch(raw_hits), noise_reranker)
    assert await noise_service.search(SemanticSearchRequest("character_01", 1, "量子色动力学与火星殖民")) == ()

    # 3. 精排临时故障降级回退粗排时，即使粗排分 < 0.2 也不应被精排阈值误杀。
    failing_reranker = AsyncMock()
    failing_reranker.rerank.side_effect = TemporaryFailure("rerank timeout", error_type="timeout")
    degraded_service = MemorySemanticSearchService(store, _StubSnapshotSearch(raw_hits), failing_reranker)
    degraded_hits = await degraded_service.search(request)
    assert [hit.document_id for hit in degraded_hits] == ["card_high", "card_low"]
