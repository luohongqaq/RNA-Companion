"""按固定目录版本检索独立事件和主题，按单条条目独立精排后归并取最高分。

两路共用查询向量并按文档分组粗排；若调用方指定了记忆类型，仅查询对应集合。
回表后将事件卡条目、主题单日条目与主题独立概览各自作为独立候选，先按可选日期口径
过滤再执行两轮分配与 Qwen 精排；精排完成后剔除低分噪声，按同卡、同日取最高精排分
归并返回有序命中清单，同时保留独立主题概览的竞争资格。
"""

from collections.abc import Sequence
import logging
from dataclasses import replace

from contracts.memory import (
    EventCardMemoryDetail, SemanticMemoryHit, SemanticMemoryKind, SemanticSearchRequest,
    TopicMemoryDetail,
)
from shared.errors import InvalidInputError, TemporaryFailure
from shared.tokens import TokenCounter

from .domain.pagination import require_id
from .domain.retrieval import (
    RerankCandidate, SemanticRerankInput, SnapshotIndexVersions, SnapshotVectorHit,
)
from .domain.snapshot import SnapshotMemoryType
from .memory_store import MemoryStore
from .prompts.qwen_online_rerank import QWEN_ONLINE_RERANK_INSTRUCTION
from .retrieval.reranker import Reranker
from .retrieval.rerank_input_processor import RerankInputProcessor
from .vector.snapshot_search import SnapshotSearch


logger = logging.getLogger("rna_companion.memory.semantic_search")

# 向量粗排每路最多取回的不同文档分组数。
DEFAULT_COARSE_GROUP_LIMIT = 12
# 两轮分配第一轮优先覆盖的不同文档目标数。
DEFAULT_RERANK_DISTINCT_TARGET = 14
# 在线精排最低相关度阈值：低于该分数的候选视为与本次查询无关，直接剔除以减少噪声与 Token 消耗。
DEFAULT_MIN_RERANK_SCORE = 0.2


class MemorySemanticSearchService:
    """将分组向量命中拆为单条条目与独立概览候选，经前移过滤、两轮分配和独立精排后按同卡/同日取最大值。"""

    def __init__(
        self,
        store: MemoryStore,
        search_index: SnapshotSearch,
        reranker: Reranker | None,
        *,
        rerank_limit: int = 24,
        distinct_target: int | None = None,
        coarse_group_limit: int = DEFAULT_COARSE_GROUP_LIMIT,
        min_rerank_score: float = DEFAULT_MIN_RERANK_SCORE,
        counter: TokenCounter | None = None,
    ) -> None:
        """绑定在线语义检索依赖与两轮分配上限。

        Args:
            store: 读取目录与对应版本的公开正文。
            search_index: 两路并发的分组向量检索端口。
            reranker: 精排端口，未配置时沿用粗排分数。
            rerank_limit: 两轮分配后允许送入精排的最大候选条数，默认 24。
            distinct_target: 第一轮优先覆盖的不同文档数，默认 min(14, rerank_limit)。
            coarse_group_limit: 向量粗排每路最多返回的不同文档分组数，默认 12。
            min_rerank_score: 精排后保留候选的最低分数阈值，默认 0.2；精排降级回退粗排时不适用。
            counter: 可选本地分词计数器，传入时额外保证单条精排文本不超过 600 Token。

        Raises:
            ValueError: 任一上限配置或阈值非法。
        """
        if rerank_limit < 1:
            raise ValueError("在线精排名额必须为正整数")
        if coarse_group_limit < 1:
            raise ValueError("粗排分组上限必须为正整数")
        if not 0.0 <= min_rerank_score <= 1.0:
            raise ValueError("在线精排最低相关度阈值必须在 0.0 到 1.0 之间")
        resolved_target = (
            min(DEFAULT_RERANK_DISTINCT_TARGET, rerank_limit)
            if distinct_target is None
            else distinct_target
        )
        if resolved_target < 0:
            raise ValueError("第一轮覆盖目标不能为负数")

        self._store = store
        self._index = search_index
        self._reranker = reranker
        self._coarse_group_limit = coarse_group_limit
        self._min_rerank_score = min_rerank_score
        self._input_processor = RerankInputProcessor(
            counter, rerank_limit=rerank_limit, distinct_target=resolved_target,
        )

    async def search(
        self,
        request: SemanticSearchRequest,
    ) -> tuple[SemanticMemoryHit, ...]:
        """执行一次在线语义检索：下推类型过滤、前移日期过滤、按单条条目独立精排后同卡/同日取最大值。

        Args:
            request: 首屏或主动搜索使用的快照、查询文本和筛选条件。

        Returns:
            按精排最高分降序排列的语义命中元组（每条对应事件卡、主题单日日块或独立概览）；
            精排临时不可用时保留粗排分数顺序。

        Raises:
            InvalidInputError: 角色标识或语义查询为空。
        """
        character_id = require_id(request.character_id, "角色标识")
        snapshot_version = request.snapshot_version
        query = request.query
        if not query.strip():
            raise InvalidInputError("语义查询不能为空")

        # 1. 读取当前快照允许检索的版本白名单，并把类型约束直接下推到向量检索入口。
        versions = await self._store.read_snapshot_index_versions(character_id, snapshot_version)
        scoped_versions = self._scope_versions_by_kinds(versions, request.kinds)
        if not scoped_versions.events and not scoped_versions.topics:
            return ()

        raw_hits = await self._index.search(
            request, scoped_versions, limit=self._coarse_group_limit,
        )
        if not raw_hits:
            return ()

        # 2. 按粗排分降序去重并按文档回表一次，为每条命中条目与独立概览构造独立精排候选。
        ranked_vector_hits = self._dedupe_hits(raw_hits)
        memory_details_by_document = await self._load_details(
            character_id, snapshot_version, ranked_vector_hits,
        )
        # 3. 把命中拆成独立文本，按日期和名额筛选，保留编号与原始位置的对应关系。
        rerank_input = self._input_processor.prepare_rerank_input(
            request, ranked_vector_hits, memory_details_by_document,
        )
        if not rerank_input.candidates:
            return ()

        # 4. 每条文本独立打分。精排暂时不可用时保留粗排分。
        scores, reranked = await self._score_candidates(
            character_id, snapshot_version, query, rerank_input.candidates,
        )

        # 5. 同卡、同一主题日块分别取最高分，主题概览独立展示。
        return self._merge_memory_hits(rerank_input, scores, reranked=reranked)

    @staticmethod
    def _scope_versions_by_kinds(
        versions: SnapshotIndexVersions,
        kinds: Sequence[SemanticMemoryKind],
    ) -> SnapshotIndexVersions:
        """按请求的记忆类型裁剪版本白名单，跳过未请求集合的向量查询。

        Args:
            versions: 固定快照的完整事件与主题版本白名单。
            kinds: 请求允许检索的记忆类型。

        Returns:
            裁剪后的 `SnapshotIndexVersions`。
        """
        allowed = set(kinds)
        return SnapshotIndexVersions(
            events=versions.events if SemanticMemoryKind.EVENT in allowed else (),
            topics=versions.topics if SemanticMemoryKind.TOPIC in allowed else (),
        )

    @staticmethod
    def _dedupe_hits(hits: tuple[SnapshotVectorHit, ...]) -> list[SnapshotVectorHit]:
        """按粗排分降序排列并去除完全相同的分区命中。

        Args:
            hits: 两路分组粗排返回的原始分区命中。

        Returns:
            按粗排分降序、同分按稳定标识排列的唯一分区命中列表。
        """
        ordered = sorted(hits, key=lambda hit: (-hit.score, hit.kind, hit.document_id, hit.section_key))
        deduped: list[SnapshotVectorHit] = []
        seen: set[tuple[SnapshotMemoryType, str, int, str]] = set()
        for hit in ordered:
            key = (hit.kind, hit.document_id, hit.revision, hit.section_key)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(hit)
        return deduped

    async def _load_details(
        self,
        character_id: str,
        snapshot_version: int,
        hits: list[SnapshotVectorHit],
    ) -> dict[tuple[SnapshotMemoryType, str], EventCardMemoryDetail | TopicMemoryDetail]:
        """按文档去重回表读取粗排命中对应的快照公开正文。

        Args:
            character_id: 当前角色标识。
            snapshot_version: 本轮固定的目录版本。
            hits: 粗排去重后的分区命中列表。

        Returns:
            以 `(memory_type, document_id)` 为键的公开详情映射。
        """
        details: dict[tuple[SnapshotMemoryType, str], EventCardMemoryDetail | TopicMemoryDetail] = {}
        for hit in hits:
            key = (hit.kind, hit.document_id)
            if key in details:
                continue
            if hit.kind is SnapshotMemoryType.TOPIC:
                details[key] = await self._store.read_snapshot_topic_detail(
                    character_id, snapshot_version, hit.document_id,
                )
            else:
                details[key] = await self._store.read_snapshot_event_card_detail(
                    character_id, snapshot_version, hit.document_id,
                )
        return details

    def _merge_memory_hits(
        self,
        rerank_input: SemanticRerankInput,
        score_by_candidate_id: dict[str, float],
        *,
        reranked: bool,
    ) -> tuple[SemanticMemoryHit, ...]:
        """过滤低分条目后，按事件卡、主题单日日块、主题独立概览取最高分归并输出。

        Args:
            rerank_input: 本次送去打分的独立文本及对应的原始命中位置。
            score_by_candidate_id: 精排或粗排得分映射。
            reranked: 本次是否真实经过精排（精排降级时不套用最低分阈值）。

        Returns:
            按归并后最高得分降序排列的 `SemanticMemoryHit` 元组。
        """
        unit_best_score: dict[tuple[object, ...], float] = {}
        unit_template_hit: dict[tuple[object, ...], SemanticMemoryHit] = {}
        unit_scored_entries: dict[tuple[object, ...], list[tuple[float, str]]] = {}

        for candidate in rerank_input.candidates:
            score = score_by_candidate_id.get(candidate.candidate_id, candidate.dense_score)
            if reranked and score < self._min_rerank_score:
                continue
            hit = rerank_input.candidate_by_id[candidate.candidate_id].hit
            unit_key = (hit.kind, hit.document_id, hit.matched_dates, hit.overview_matched)
            previous_score = unit_best_score.get(unit_key)
            if previous_score is None or score > previous_score:
                unit_best_score[unit_key] = score
                unit_template_hit[unit_key] = hit
            entry_bucket = unit_scored_entries.setdefault(unit_key, [])
            for entry_id in hit.matched_entry_ids:
                entry_bucket.append((score, entry_id))

        merged_scored_hits: list[tuple[float, SemanticMemoryHit]] = []
        for unit_key, best_score in unit_best_score.items():
            template = unit_template_hit[unit_key]
            sorted_entries = sorted(
                unit_scored_entries.get(unit_key, ()),
                key=lambda pair: (-pair[0], pair[1]),
            )
            ordered_entry_ids = tuple(dict.fromkeys(entry_id for _, entry_id in sorted_entries))
            merged_hit = replace(template, matched_entry_ids=ordered_entry_ids)
            merged_scored_hits.append((best_score, merged_hit))

        merged_scored_hits.sort(
            key=lambda pair: (
                -pair[0],
                pair[1].kind,
                pair[1].document_id,
                pair[1].matched_dates,
                pair[1].overview_matched,
            ),
        )
        return tuple(hit for _, hit in merged_scored_hits)

    async def _score_candidates(
        self,
        character_id: str,
        snapshot_version: int,
        query: str,
        candidates: Sequence[RerankCandidate],
    ) -> tuple[dict[str, float], bool]:
        """调用精排端口为每条独立精排候选打分，临时故障时回退使用粗排分。

        Args:
            character_id: 当前角色标识。
            snapshot_version: 本轮固定的目录版本。
            query: 本次语义查询文本。
            candidates: 准备送入精排的候选列表。

        Returns:
            `(以 candidate_id 为键的最终得分映射, 是否真实经过精排)`。
        """
        fallback_scores = {candidate.candidate_id: candidate.dense_score for candidate in candidates}
        if self._reranker is None or not candidates:
            return fallback_scores, False
        try:
            ranked = await self._reranker.rerank(
                query, candidates, top_n=len(candidates), instruct=QWEN_ONLINE_RERANK_INSTRUCTION,
            )
        except TemporaryFailure as exc:
            logger.warning(
                "memory.online_rerank_degraded character_id=%s snapshot_version=%d "
                "candidates=%d error_type=%s",
                character_id, snapshot_version, len(candidates), exc.error_type,
            )
            return fallback_scores, False
        return {item.candidate_id: item.score for item in ranked}, True
