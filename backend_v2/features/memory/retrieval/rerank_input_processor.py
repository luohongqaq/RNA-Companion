"""把在线检索的向量命中整理为可独立打分的条目和概览。

语义搜索服务负责回表和调用模型。这里依据正文定位条目、筛选日期、分配精排名额，
最后给入选材料编号，供服务按编号把模型分数对应回原始记忆。
"""

from datetime import date

from contracts.memory import (
    DateFilterKind, EventCardMemoryDetail, SemanticMemoryHit, SemanticMemoryKind,
    SemanticSearchRequest, TopicMemoryContent, TopicMemoryDetail,
)
from shared.allocation import TwoRoundAllocator
from shared.tokens import TokenCounter

from ..domain.retrieval import SemanticRerankInput, SemanticSearchCandidate, SnapshotVectorHit
from ..domain.snapshot import SnapshotMemoryType

# 单条精排候选的摘录字数与 Token 上限，防止超长条目撑爆精排模型输入；完整正文由召回阶段按需展开。
MAX_RERANK_CHARACTERS = 600
MAX_RERANK_TOKENS = 600
# 每张事件卡或每个主题单日日块最多取多少条粗排最高的独立条目进入精排竞争，避免单日挤占全部名额。
MAX_ENTRIES_PER_UNIT_FOR_RERANK = 3


class RerankInputProcessor:
    """从正式记忆构造在线精排候选，不访问仓储或模型。"""

    def __init__(
        self, counter: TokenCounter | None, *, rerank_limit: int, distinct_target: int,
    ) -> None:
        """设置精排文本与候选数量预算。

        Args:
            counter: 分词器，未配置时仅按字符数截断。
            rerank_limit: 单次送入精排的独立文本总数上限。
            distinct_target: 第一轮优先覆盖的不同文档数。
        """
        self._counter = counter
        self._rerank_limit = rerank_limit
        self._distinct_target = distinct_target

    def prepare_rerank_input(
        self, request: SemanticSearchRequest, ranked_vector_hits: list[SnapshotVectorHit],
        memory_details_by_document: dict[
            tuple[SnapshotMemoryType, str], EventCardMemoryDetail | TopicMemoryDetail,
        ],
    ) -> SemanticRerankInput:
        """从粗排命中中选出本次要打分的文本，并保留原始记忆位置。

        Args:
            request: 本次检索的日期范围和口径。
            ranked_vector_hits: 已去重的分区命中。
            memory_details_by_document: 固定快照下查到的正文。

        Returns:
            已编号的精排文本和编号对应的原始候选。
        """
        candidates = self._build_rerank_candidates(ranked_vector_hits, memory_details_by_document)
        if request.start_date is not None or request.end_date is not None:
            candidates = self._filter_candidates_by_date(
                candidates, memory_details_by_document, start_date=request.start_date,
                end_date=request.end_date, date_basis=request.date_basis,
            )
        # 先筛日期再限额，否则同卡前三条都在范围外时，第四条也会被排除。
        eligible = self._limit_entries_per_unit(candidates)
        # 第一轮优先覆盖不同文档，第二轮按粗排分补充其余条目。
        selected = TwoRoundAllocator.allocate(
            eligible,
            group_key=lambda candidate: (candidate.hit.kind, candidate.hit.document_id),
            limit=self._rerank_limit,
            distinct_target=self._distinct_target,
        )
        return SemanticRerankInput.from_candidates(selected)

    def _build_rerank_candidates(
        self,
        ranked_vector_hits: list[SnapshotVectorHit],
        memory_details_by_document: dict[
            tuple[SnapshotMemoryType, str], EventCardMemoryDetail | TopicMemoryDetail,
        ],
    ) -> list[SemanticSearchCandidate]:
        """将原始分区命中展开为独立条目和独立概览的精排候选。

        按文档聚合命中，每份正文只建立一次条目索引。主题概览与日块分别参与排序。

        Args:
            ranked_vector_hits: 已按粗排分降序排列的唯一分区命中列表。
            memory_details_by_document: 文档公开详情映射。

        Returns:
            按粗排分降序排列的独立精排候选列表。
        """
        hits_by_document: dict[tuple[SnapshotMemoryType, str], list[SnapshotVectorHit]] = {}
        for hit in ranked_vector_hits:
            hits_by_document.setdefault((hit.kind, hit.document_id), []).append(hit)

        rerank_candidates: list[SemanticSearchCandidate] = []
        for document_key, hits in hits_by_document.items():
            detail = memory_details_by_document[document_key]
            entries_by_id = {entry.entry_id: entry for entry in detail.document.entries}
            entry_scores: dict[str, float] = {}
            overview_hits: list[SnapshotVectorHit] = []
            for hit in hits:
                valid_ids = [entry_id for entry_id in hit.entry_ids if entry_id in entries_by_id]
                if not valid_ids:
                    overview_hits.append(hit)
                # 分区已按分数降序排列，同条目首次出现即为最高分。
                for entry_id in valid_ids:
                    entry_scores.setdefault(entry_id, hit.score)

            for entry_id, dense_score in entry_scores.items():
                if isinstance(detail, EventCardMemoryDetail):
                    kind = SemanticMemoryKind.EVENT
                    acquire_date = detail.acquire_date
                    rerank_text = self._render_event_entry_rerank_text(detail, entry_id)
                else:
                    kind = SemanticMemoryKind.TOPIC
                    acquire_date = entries_by_id[entry_id].acquire_time
                    rerank_text = self._render_topic_entry_rerank_text(detail, acquire_date, entry_id)
                rerank_candidates.append(SemanticSearchCandidate(
                    hit=SemanticMemoryHit(
                        kind=kind,
                        document_id=detail.document_id,
                        revision=detail.revision,
                        matched_entry_ids=(entry_id,),
                        matched_dates=(acquire_date,),
                        matched_segments=(),
                        overview_matched=False,
                    ),
                    dense_score=dense_score,
                    rerank_text=rerank_text,
                ))

            # 事件标题仅在没有正文命中时兜底。主题描述、现状及阶段则始终有独立名额。
            if not overview_hits:
                continue
            if isinstance(detail, EventCardMemoryDetail) and entry_scores:
                continue
            is_topic = isinstance(detail, TopicMemoryDetail)
            matched_segments: list[int] = []
            if isinstance(detail, TopicMemoryDetail):
                section_keys = tuple(dict.fromkeys(hit.section_key for hit in overview_hits))
                for section_key in section_keys:
                    raw_number = section_key.partition(":")[2]
                    if section_key.startswith("segment_") and raw_number.isdigit():
                        if int(raw_number) not in matched_segments:
                            matched_segments.append(int(raw_number))
                rerank_text = self._render_topic_overview_rerank_text(detail, section_keys)
            else:
                rerank_text = self._render_event_card_fallback_rerank_text(detail)
            rerank_candidates.append(SemanticSearchCandidate(
                hit=SemanticMemoryHit(
                    kind=SemanticMemoryKind.TOPIC if is_topic else SemanticMemoryKind.EVENT,
                    document_id=detail.document_id,
                    revision=detail.revision,
                    matched_entry_ids=(),
                    matched_dates=() if is_topic else (detail.acquire_date,),
                    matched_segments=tuple(matched_segments),
                    overview_matched=is_topic,
                ),
                dense_score=overview_hits[0].score,
                rerank_text=rerank_text,
            ))

        rerank_candidates.sort(
            key=lambda candidate: (
                -candidate.dense_score,
                candidate.hit.kind,
                candidate.hit.document_id,
                candidate.hit.matched_dates,
                candidate.hit.overview_matched,
                candidate.hit.matched_entry_ids,
            ),
        )
        return rerank_candidates

    @staticmethod
    def _limit_entries_per_unit(candidates: list[SemanticSearchCandidate]) -> list[SemanticSearchCandidate]:
        """按粗排顺序限制同一事件卡或主题日块的条目数。

        Args:
            candidates: 已完成日期过滤的候选，主题概览没有获知日，单独计数。

        Returns:
            保留原始顺序的限额内候选。
        """
        counts: dict[tuple[SemanticMemoryKind, str, tuple[date, ...]], int] = {}
        selected: list[SemanticSearchCandidate] = []
        for candidate in candidates:
            hit = candidate.hit
            unit = (hit.kind, hit.document_id, hit.matched_dates)
            count = counts.get(unit, 0)
            if count < MAX_ENTRIES_PER_UNIT_FOR_RERANK:
                selected.append(candidate)
                counts[unit] = count + 1
        return selected

    @classmethod
    def _filter_candidates_by_date(
        cls,
        candidates: list[SemanticSearchCandidate],
        memory_details_by_document: dict[
            tuple[SnapshotMemoryType, str], EventCardMemoryDetail | TopicMemoryDetail,
        ],
        *,
        start_date: date | None,
        end_date: date | None,
        date_basis: DateFilterKind,
    ) -> list[SemanticSearchCandidate]:
        """在精排前按获知日或发生日过滤候选；发生日全无命中时自动退回获知日过滤。

        Args:
            candidates: 待过滤的独立精排候选列表。
            memory_details_by_document: 文档公开详情映射。
            start_date: 起始日期下限（含）。
            end_date: 结束日期上限（含）。
            date_basis: 日期筛选口径。

        Returns:
            满足日期区间条件的候选列表。
        """
        if date_basis is DateFilterKind.OCCURRENCE:
            occurrence_matches = [
                candidate
                for candidate in candidates
                if cls._candidate_matches_date(
                    candidate,
                    memory_details_by_document,
                    start_date=start_date,
                    end_date=end_date,
                    date_basis=DateFilterKind.OCCURRENCE,
                )
            ]
            if occurrence_matches:
                return occurrence_matches

        return [
            candidate
            for candidate in candidates
            if cls._candidate_matches_date(
                candidate,
                memory_details_by_document,
                start_date=start_date,
                end_date=end_date,
                date_basis=DateFilterKind.ACQUIRE,
            )
        ]

    @classmethod
    def _candidate_matches_date(
        cls,
        candidate: SemanticSearchCandidate,
        memory_details_by_document: dict[
            tuple[SnapshotMemoryType, str], EventCardMemoryDetail | TopicMemoryDetail,
        ],
        *,
        start_date: date | None,
        end_date: date | None,
        date_basis: DateFilterKind,
    ) -> bool:
        """判断单条精排候选是否落在指定的获知日或发生日区间内。

        Args:
            candidate: 待检查的精排候选。
            memory_details_by_document: 文档公开详情映射。
            start_date: 起始日期下限（含）。
            end_date: 结束日期上限（含）。
            date_basis: 日期筛选口径。

        Returns:
            命中日期范围时返回 True。
        """
        hit = candidate.hit
        if hit.overview_matched:
            return False

        if date_basis is DateFilterKind.ACQUIRE:
            return any(cls._date_in_range(day, start_date, end_date) for day in hit.matched_dates)

        memory_type = (
            SnapshotMemoryType.EVENT
            if hit.kind is SemanticMemoryKind.EVENT
            else SnapshotMemoryType.TOPIC
        )
        detail = memory_details_by_document[(memory_type, hit.document_id)]
        # 正文和发生日必须来自同一条陈述。只有纯标题命中的事件卡才检查整卡。
        matched_ids = hit.matched_entry_ids
        return any(
            (entry.entry_id in matched_ids or (not matched_ids and hit.kind is SemanticMemoryKind.EVENT))
            and cls._date_in_range(entry.occurrence_time, start_date, end_date)
            for entry in detail.document.entries
        )

    @staticmethod
    def _date_in_range(value: date | None, start_date: date | None, end_date: date | None) -> bool:
        """判断单个日期是否落在闭区间 `[start_date, end_date]` 内。

        Args:
            value: 待检查日期；None 时返回 False。
            start_date: 起始日期下限（含）。
            end_date: 结束日期上限（含）。

        Returns:
            落在区间内时返回 True。
        """
        if value is None:
            return False
        if start_date is not None and value < start_date:
            return False
        if end_date is not None and value > end_date:
            return False
        return True

    def _clip_rerank_text(self, text: str) -> str:
        """将单条精排文本截断在字符与 Token 硬上限内，防止超长条目撑爆精排模型输入。

        Args:
            text: 待送入精排模型的原始候选文本。

        Returns:
            同时满足字符上限与可选 Token 上限的精排文本。
        """
        clipped = text[:MAX_RERANK_CHARACTERS]
        if self._counter is not None:
            end_index = self._counter.find_prefix_end(clipped, MAX_RERANK_TOKENS)
            clipped = clipped[:end_index]
        return clipped

    def _render_event_entry_rerank_text(
        self,
        detail: EventCardMemoryDetail,
        entry_id: str,
    ) -> str:
        """为事件卡单条命中条目构造独立精排文本。

        Args:
            detail: 独立事件卡公开详情。
            entry_id: 当前独立候选对应的条目标识。

        Returns:
            不超过单条硬上限的精排文本。
        """
        entries_by_id = {entry.entry_id: entry for entry in detail.document.entries}
        lines = [f"{detail.title[:120]}（{detail.acquire_date}）"]
        entry = entries_by_id.get(entry_id)
        if entry is not None:
            lines.append(entry.statement)
        return self._clip_rerank_text("\n".join(dict.fromkeys(lines)))

    def _render_event_card_fallback_rerank_text(
        self,
        detail: EventCardMemoryDetail,
    ) -> str:
        """为仅标题命中的事件卡补充前几条公开陈述构造精排文本。

        Args:
            detail: 独立事件卡公开详情。

        Returns:
            不超过单条硬上限的精排文本。
        """
        lines = [f"{detail.title[:120]}（{detail.acquire_date}）"]
        for entry in detail.document.entries[:MAX_ENTRIES_PER_UNIT_FOR_RERANK]:
            lines.append(entry.statement[:180])
        return self._clip_rerank_text("\n".join(dict.fromkeys(lines)))

    def _render_topic_entry_rerank_text(
        self,
        detail: TopicMemoryDetail,
        acquire_date: date,
        entry_id: str,
    ) -> str:
        """为主题单日单条命中条目构造独立精排文本。

        Args:
            detail: 主题公开详情。
            acquire_date: 本条目对应的获知日期。
            entry_id: 当前独立候选对应的条目标识。

        Returns:
            不超过单条硬上限的精排文本。
        """
        entries_by_id = {entry.entry_id: entry for entry in detail.document.entries}
        lines = [f"{detail.title[:120]}（{acquire_date}）"]
        entry = entries_by_id.get(entry_id)
        if entry is not None:
            lines.append(entry.statement)
        return self._clip_rerank_text("\n".join(dict.fromkeys(lines)))

    def _render_topic_overview_rerank_text(
        self,
        detail: TopicMemoryDetail,
        section_keys: tuple[str, ...],
    ) -> str:
        """为独立主题概览候选构造精排摘录，不含内部引用。

        Args:
            detail: 主题公开详情。
            section_keys: 命中的概览或阶段分区键。

        Returns:
            不超过单条硬上限的精排文本。
        """
        lines = [detail.title[:120]]
        for section_key in section_keys[:MAX_ENTRIES_PER_UNIT_FOR_RERANK]:
            lines.append(self._overview_text(detail.document, section_key)[:240])
        return self._clip_rerank_text("\n".join(dict.fromkeys(lines)))

    @staticmethod
    def _overview_text(document: TopicMemoryContent, section_key: str) -> str:
        """取命中阶段或整题的公开背景，不发送内部引用。

        Args:
            document: 本版公开主题。
            section_key: 向量分区键。

        Returns:
            命中的描述或现状，名称命中时附带整题描述。
        """
        family, _, number = section_key.partition(":")
        if number and number.isdigit():
            index = int(number) - 1
            if 0 <= index < len(document.segments):
                segment = document.segments[index]
                if family == "segment_state" and segment.current_state:
                    return segment.current_state.text
                return f"{segment.segment_title} {segment.topic_identity}"
        if family == "topic_state":
            return document.current_state.text
        return document.topic_identity
