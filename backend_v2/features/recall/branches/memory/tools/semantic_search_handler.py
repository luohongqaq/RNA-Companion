"""执行 `semantic_search` 工具与首屏预查的两轮分配、缓存复用和翻页逻辑。

新查询先查 `recall_tool_cache`（按 `(character_id, snapshot_version, "semantic_search", query_binding)`
跨回合复用），未命中时调用注入的 `search_memories` 回调下推类型与日期约束执行精排，
再由 `RecallMaterialReader` 按单次搜索文档缓存还原 ≤ 600 Token 预览材料。
单页展示使用 `TwoRoundAllocator`（第一轮优先覆盖 10 个不同记忆文档，第二轮补高分日块至最多 15 份，
受 8192 Token 页预算硬兜底）。翻页时按材料标识剔除已读项，缓存有效时复用精排结果。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date
from typing import Any

from contracts.memory import (
    DateFilterKind, EventCardMemoryDetail, SemanticMemoryHit, SemanticMemoryKind,
    SemanticSearchRequest, TopicMemoryDetail,
)
from shared.pagination import RankedPaginator
from shared.tokens import TokenCounter

from features.recall.config import RecallConfig
from features.recall.domain.cursor import RecallCursorTable
from ..domain.execution import MemoryToolContext, RecallToolExecution, ToolExecutionOutcome, ToolExecutionStatus
from ..domain.numbering import MemoryNumbering
from ..domain.search import RecallToolCacheRecord, SearchMaterial
from ..domain.tools import (
    DateBasis,
    MemoryKind,
    MemoryPreview,
    RecallItem,
    RecallPage,
    SelectionKind,
    SemanticSearchArguments,
)
from ..material_reader import RecallMaterialReader
from .base import MemoryToolHandler
from .budget import RecallTextBudget

SearchMemories = Callable[[SemanticSearchRequest], Awaitable[tuple[SemanticMemoryHit, ...]]]
ReadToolCache = Callable[
    [str, int, str, Mapping[str, Any]],
    Awaitable[RecallToolCacheRecord | None],
]
SaveToolCache = Callable[
    [str, int, str, Mapping[str, Any], Mapping[str, Any]],
    Awaitable[RecallToolCacheRecord],
]


class SemanticSearchToolHandler(MemoryToolHandler):
    """处理语义检索、跨回合命中缓存复用、两轮分页分配与编号输出。"""

    def __init__(
        self,
        *,
        search_memories: SearchMemories,
        material_reader: RecallMaterialReader,
        counter: TokenCounter,
        config: RecallConfig | None = None,
        read_tool_cache: ReadToolCache | None = None,
        save_tool_cache: SaveToolCache | None = None,
    ) -> None:
        """分别注入在线语义检索回调、快照材料预览读取器、分词计数器与可选跨回合缓存。

        Args:
            search_memories: 在线语义检索与重排回调（如 `MemorySemanticSearchService.search`）。
            material_reader: 按固定快照还原事件卡、主题日块或概览预览的读取器。
            counter: 选材模型使用的本地分词计数器。
            config: 单页条数、广度目标与 Token 预算配置。
            read_tool_cache: 可选按快照版本读取语义命中缓存的回调。
            save_tool_cache: 可选按快照版本保存语义命中缓存的回调。
        """
        super().__init__(counter=counter, config=config)
        self._search_memories = search_memories
        self._material_reader = material_reader
        self._read_tool_cache = read_tool_cache
        self._save_tool_cache = save_tool_cache

    async def run(
        self,
        context: MemoryToolContext,
        arguments: SemanticSearchArguments,
        pending_tool_execution: RecallToolExecution,
    ) -> ToolExecutionOutcome:
        """执行一次 `semantic_search` 工具调用（含首页与翻页）。

        Args:
            context: 当前召回的角色、快照版本和临时编号表。
            arguments: 通过协议校验的语义检索参数。
            pending_tool_execution: 尚未填入执行结果的当前工具调用记录。

        Returns:
            包含 `RecallPage`、更新后编号表和轻量执行摘要的 `ToolExecutionOutcome`。
        """
        # 1. 校验续页的快照和查询条件，再取出已展示的材料标识。
        query_binding = self._build_query_binding(arguments)
        shown_keys: set[str] = set()
        if arguments.cursor is not None:
            payload = self.resolve_cursor(
                context.cursor_table,
                arguments.cursor,
                cursor_kind="semantic_search",
                snapshot_version=context.snapshot_version,
                query_binding=query_binding,
            )
            shown_keys = set(payload["shown_keys"])

        return await self._execute_search(
            context=context,
            arguments=arguments,
            pending_tool_execution=pending_tool_execution,
            cursor_kind="semantic_search",
            query_binding=query_binding,
            shown_keys=shown_keys,
        )

    async def run_as_fallback(
        self,
        context: MemoryToolContext,
        arguments: SemanticSearchArguments,
        pending_tool_execution: RecallToolExecution,
        *,
        cursor_kind: str,
        query_binding: Mapping[str, Any],
        shown_keys: set[str],
        extra_cursor_payload: Mapping[str, Any] | None = None,
    ) -> ToolExecutionOutcome:
        """供其他工具（如 `keyword_search`）在无命中时复用语义检索与两轮分页，并沿用调用方的游标口径。

        Args:
            context: 当前召回的工具执行上下文。
            arguments: 转换后的语义检索参数（不含外部游标）。
            pending_tool_execution: 待填入结果的当前工具调用记录。
            cursor_kind: 签发下一页游标时使用的工具类型标记（如 `keyword_search`）。
            query_binding: 签发下一页游标时绑定的调用方查询条件。
            shown_keys: 此前各页已展示的材料标识。
            extra_cursor_payload: 需要一并写入短游标载荷的额外状态（如 `mode="semantic_fallback"`）。

        Returns:
            包含 `RecallPage`、更新后编号表与短游标表的 `ToolExecutionOutcome`。
        """
        return await self._execute_search(
            context=context,
            arguments=arguments,
            pending_tool_execution=pending_tool_execution,
            cursor_kind=cursor_kind,
            query_binding=query_binding,
            shown_keys=shown_keys,
            extra_cursor_payload=extra_cursor_payload,
        )

    async def _execute_search(
        self,
        *,
        context: MemoryToolContext,
        arguments: SemanticSearchArguments,
        pending_tool_execution: RecallToolExecution,
        cursor_kind: str,
        query_binding: Mapping[str, Any],
        shown_keys: set[str],
        extra_cursor_payload: Mapping[str, Any] | None = None,
    ) -> ToolExecutionOutcome:
        """执行语义检索核心流水线：查缓存/精排、按类型与日期口径过滤、两轮分页并签发短游标。

        Args:
            context: 当前召回的工具执行上下文。
            arguments: 语义检索参数。
            pending_tool_execution: 待填入结果的当前工具调用记录。
            cursor_kind: 签发下一页游标使用的工具类型标记。
            query_binding: 绑定到游标的查询条件。
            shown_keys: 此前各页已展示的材料标识。
            extra_cursor_payload: 可选写入游标载荷的附加字段。

        Returns:
            包含 `RecallPage`、更新后编号表和轻量执行摘要的 `ToolExecutionOutcome`。
        """
        # 1. 优先复用跨回合语义命中缓存；未命中时下推类型与日期条件执行精排并落缓存。
        hits, cache_hit = await self._load_or_search_hits(
            context.character_id, context.snapshot_version, arguments,
        )

        # 2. 按请求类型和日期口径（获知日或发生日，发生日无命中时自动按获知日兜底）过滤并还原预览。
        materials, date_fallback_reason = await self._materialize_filtered_hits(
            context.character_id,
            context.snapshot_version,
            hits,
            arguments,
            user_appellation=context.user_appellation,
        )

        # 3. 剔除上一页已展示项，对剩余候选跑两轮分配（保广度 + 补深度 + 8192 Token 预算）并编号。
        page, numbering, cursor_table = self._build_allocated_page(
            materials,
            numbering=context.numbering,
            cursor_table=context.cursor_table,
            snapshot_version=context.snapshot_version,
            cursor_kind=cursor_kind,
            query_binding=query_binding,
            shown_keys=shown_keys,
            extra_cursor_payload=extra_cursor_payload,
            date_fallback_reason=date_fallback_reason,
        )

        # 4. 生成轻量步骤摘要并打包产出，供上游写 recall_steps 与返回模型。
        cache_tag = "命中缓存，" if cache_hit else ""
        remaining_count = page.remaining.remaining_count if page.remaining else 0
        brief = f"{cache_tag}语义检索返回 {len(page.items)} 份预览，剩余 {remaining_count} 份"
        if date_fallback_reason:
            brief = f"{brief}（已按获知日兜底）"
        status = ToolExecutionStatus.FALLBACK if date_fallback_reason else ToolExecutionStatus.OK
        return ToolExecutionOutcome(
            tool_execution=pending_tool_execution.with_result(
                status=status,
                result_brief=brief,
            ),
            item_numbering=numbering,
            cursor_table=cursor_table,
            result_page=page,
        )

    async def build_preflight_page(
        self,
        context: MemoryToolContext,
        query: str,
    ) -> tuple[RecallPage, MemoryNumbering, RecallCursorTable]:
        """复用与 `semantic_search` 相同的缓存、两轮分配和编号规则生成首屏材料。

        Args:
            context: 当前召回的角色、快照版本、临时编号表和短游标表。
            query: 首轮预检索查询词。

        Returns:
            `(首屏 RecallPage, 更新后的编号表, 更新后的短游标表)`。
        """
        arguments = SemanticSearchArguments(
            query=query,
            kinds=(MemoryKind.EVENT, MemoryKind.TOPIC),
            reason="首屏预检索",
        )
        pending = RecallToolExecution(
            tool_call_id="preflight",
            tool_name="semantic_search",
            arguments={"query": query},
        )
        outcome = await self.run(context, arguments, pending)
        return outcome.result_page or RecallPage(), outcome.item_numbering, outcome.cursor_table

    async def _load_or_search_hits(
        self,
        character_id: str,
        snapshot_version: int,
        arguments: SemanticSearchArguments,
    ) -> tuple[tuple[SemanticMemoryHit, ...], bool]:
        """优先从跨回合工具缓存读取有序命中；未命中时下推类型与日期约束执行在线精排并落缓存。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本。
            arguments: 包含查询词、记忆类型和日期条件的语义检索参数。

        Returns:
            `(有序 SemanticMemoryHit 元组, 是否命中跨回合缓存)`。
        """
        cache_args = self._build_query_binding(arguments)
        # 全库粗排后再筛日期的旧缓存可能漏掉区间内的结果。
        if arguments.start_date or arguments.end_date:
            cache_args["date_filter"] = "before_grouping"
        if self._read_tool_cache is not None:
            cached = await self._read_tool_cache(
                character_id, snapshot_version, "semantic_search", cache_args,
            )
            if cached is not None:
                return self._parse_cached_hits(cached.payload), True

        semantic_kinds = tuple(
            SemanticMemoryKind.EVENT if kind is MemoryKind.EVENT else SemanticMemoryKind.TOPIC
            for kind in arguments.kinds
        )
        date_basis = (
            DateFilterKind.OCCURRENCE
            if arguments.date_basis is DateBasis.OCCURRENCE
            else DateFilterKind.ACQUIRE
        )
        request = SemanticSearchRequest(
            character_id=character_id,
            snapshot_version=snapshot_version,
            query=arguments.query,
            kinds=semantic_kinds,
            start_date=arguments.start_date,
            end_date=arguments.end_date,
            date_basis=date_basis,
        )
        hits = await self._search_memories(request)
        if self._save_tool_cache is not None:
            await self._save_tool_cache(
                character_id,
                snapshot_version,
                "semantic_search",
                cache_args,
                self._build_cache_payload(hits),
            )
        return hits, False

    async def _materialize_filtered_hits(
        self,
        character_id: str,
        snapshot_version: int,
        hits: Sequence[SemanticMemoryHit],
        arguments: SemanticSearchArguments,
        *,
        user_appellation: str = "对方",
    ) -> tuple[tuple[SearchMaterial, ...], str | None]:
        """按请求类型与日期口径过滤命中，并逐条还原为 ≤ 600 Token 的预览材料。

        当请求按发生日（`occurrence`）筛选但全部候选均未命中发生日时，自动回退按
        获知日（`acquire`）筛选，并返回兜底说明供透传到 `RecallPage.hint`。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本。
            hits: 精排有序命中列表。
            arguments: 语义检索过滤条件。
            user_appellation: 角色对用户的称呼，默认“对方”。

        Returns:
            `(保持原始相关性顺序的预览材料元组, 发生日兜底说明或 None)`。
        """
        allowed_kinds = set(arguments.kinds)
        all_materials: list[SearchMaterial] = []
        seen_keys: set[tuple[object, ...]] = set()
        # 单次搜索内按文档复用已读详情，同一主题命中多个日块或概览时只查询 SQLite 一次。
        event_cache: dict[str, EventCardMemoryDetail] = {}
        topic_cache: dict[str, TopicMemoryDetail] = {}

        for hit in hits:
            if hit.kind is SemanticMemoryKind.EVENT and MemoryKind.EVENT not in allowed_kinds:
                continue
            if hit.kind is SemanticMemoryKind.TOPIC and MemoryKind.TOPIC not in allowed_kinds:
                continue
            for material in await self._material_reader.read_materials(
                character_id,
                snapshot_version,
                hit,
                user_appellation=user_appellation,
                event_cache=event_cache,
                topic_cache=topic_cache,
            ):
                dedup_key = (material.kind, material.document_id, material.acquire_date)
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                all_materials.append(material)

        has_date_constraint = arguments.start_date is not None or arguments.end_date is not None
        if not has_date_constraint:
            return tuple(all_materials), None

        if arguments.date_basis is DateBasis.OCCURRENCE:
            occurrence_matched = tuple(
                material
                for material in all_materials
                if any(
                    self._within_date_range(occ_date, arguments.start_date, arguments.end_date)
                    for occ_date in material.occurrence_dates
                )
            )
            if occurrence_matched:
                return occurrence_matched, None

            # 发生日无命中时与 keyword_search / list 保持一致，自动按获知日兜底。
            acquire_fallback = tuple(
                material
                for material in all_materials
                if self._within_date_range(material.acquire_date, arguments.start_date, arguments.end_date)
            )
            if acquire_fallback:
                return (
                    acquire_fallback,
                    "按发生日未找到匹配材料，已自动按获知日返回相关候选，请结合正文核对实际发生时间。",
                )
            return (), None

        acquire_matched = tuple(
            material
            for material in all_materials
            if self._within_date_range(material.acquire_date, arguments.start_date, arguments.end_date)
        )
        return acquire_matched, None

    def _build_allocated_page(
        self,
        materials: Sequence[SearchMaterial],
        *,
        numbering: MemoryNumbering,
        cursor_table: RecallCursorTable,
        snapshot_version: int,
        cursor_kind: str,
        query_binding: Mapping[str, Any],
        shown_keys: set[str],
        extra_cursor_payload: Mapping[str, Any] | None = None,
        date_fallback_reason: str | None = None,
    ) -> tuple[RecallPage, MemoryNumbering, RecallCursorTable]:
        """剔除上一页已展示项，对剩余候选执行两轮分配并签发下一页短游标。

        Args:
            materials: 本次查询过滤后的完整有序预览列表。
            numbering: 当前轮次的临时编号表。
            cursor_table: 当前轮次的短游标表。
            snapshot_version: 固定的目录快照版本。
            query_binding: 游标绑定的查询条件字典。
            shown_keys: 此前各页已展示的材料标识。

        Returns:
            `(RecallPage, 更新后的编号表, 更新后的短游标表)`。
        """
        # 1. 过滤掉上一页已经展示给模型的候选，只对剩余候选重新做两轮分配。
        # 缓存未命中时重新精排可能改变先后次序，按材料身份去重。
        remaining_ranked = [item for item in materials if item.record_key() not in shown_keys]
        if not remaining_ranked:
            return RecallPage(), numbering, cursor_table

        # 2. 两轮分配：第一轮优先覆盖不同记忆文档（事件卡或主题），第二轮补高分日块，受 8192 Token 兜底。
        selected_ranked = RankedPaginator.select(
            remaining_ranked,
            group_key=SearchMaterial.group_key,
            limit=self._config.page_item_limit,
            distinct_target=self._config.semantic_page_distinct_memory_docs,
            cost=lambda item: self._counter.count(item.content),
            budget=self._config.page_token_budget,
        )

        # 3. 为入选材料分配或复用本轮临时编号，累计实际 Token 消耗。
        selected_keys = {item.record_key() for item in selected_ranked}
        updated_numbering = numbering
        page_items: list[RecallItem] = []
        used_tokens = 0
        any_truncated = False

        for material in selected_ranked:
            content, continuation = RecallTextBudget.slice_text(
                material.content, self._counter, char_offset=0, max_tokens=self._config.page_token_budget,
            )
            item_id, updated_numbering = updated_numbering.assign(
                kind=material.kind,
                document_id=material.document_id,
                revision=material.revision,
                title=material.title,
                acquire_date=material.acquire_date,
                segment_index=material.segment_index,
            )
            page_items.append(RecallItem(
                id=item_id,
                kind=material.kind,
                title=material.title,
                content=content,
                date=material.acquire_date,
                segment_index=material.segment_index,
            ))
            used_tokens += self._counter.count(content)
            any_truncated |= material.truncated or continuation is not None

        # 4. 将本页未选中的剩余材料打包成无编号导航预览和下一页短游标。
        leftover = [item for item in remaining_ranked if item.record_key() not in selected_keys]
        updated_cursor_table = cursor_table
        next_cursor: str | None = None
        remaining = None
        if leftover:
            previews = tuple(
                MemoryPreview(
                    kind=MemoryKind.EVENT if item.kind is SelectionKind.EVENT else MemoryKind.TOPIC,
                    title=item.title,
                    start_date=item.acquire_date,
                    end_date=item.acquire_date,
                )
                for item in leftover[:3]
            )
            remaining = self.build_remaining_materials(
                remaining_count=len(leftover),
                previews=previews,
                used_tokens=used_tokens,
            )
            cursor_payload: dict[str, Any] = {
                "shown_keys": sorted(shown_keys | selected_keys),
            }
            if extra_cursor_payload:
                cursor_payload.update(extra_cursor_payload)
            next_cursor, updated_cursor_table = self.issue_cursor(
                updated_cursor_table,
                cursor_kind=cursor_kind,
                snapshot_version=snapshot_version,
                query_binding=query_binding,
                payload=cursor_payload,
            )

        hints: list[str] = []
        if date_fallback_reason:
            hints.append(date_fallback_reason)
        if any_truncated:
            hints.append("部分条目正文过长已展示摘要预览，如需完整内容可调用 expand。")
        hint = "；".join(hints) if hints else None
        return RecallPage(
            items=tuple(page_items),
            next_cursor=next_cursor,
            remaining=remaining,
            hint=hint,
        ), updated_numbering, updated_cursor_table

    @staticmethod
    def _within_date_range(
        item_date: date | None,
        start_date: date | None,
        end_date: date | None,
    ) -> bool:
        """检查材料获知日是否落在指定区间内（无日期约束时直接放行）。

        Args:
            item_date: 材料的获知日；主题概览可为 None。
            start_date: 起始日期下限（含）。
            end_date: 结束日期上限（含）。

        Returns:
            满足区间条件时返回 True。
        """
        if start_date is None and end_date is None:
            return True
        if item_date is None:
            return False
        if start_date is not None and item_date < start_date:
            return False
        if end_date is not None and item_date > end_date:
            return False
        return True

    @staticmethod
    def _build_query_binding(arguments: SemanticSearchArguments) -> dict[str, Any]:
        """构造绑定到游标上的规范化查询条件，翻页时用于校验条件未被修改。

        Args:
            arguments: 语义检索参数。

        Returns:
            包含查询词、类型与日期范围的查询条件字典。
        """
        return {
            "query": arguments.query.strip(),
            "kinds": sorted(kind.value for kind in arguments.kinds),
            "start_date": arguments.start_date.isoformat() if arguments.start_date else None,
            "end_date": arguments.end_date.isoformat() if arguments.end_date else None,
            "date_basis": arguments.date_basis.value,
        }

    @staticmethod
    def _build_cache_payload(hits: Sequence[SemanticMemoryHit]) -> dict[str, Any]:
        """将精排有序命中整理为不依赖临时编号的缓存载荷，准备写入 `recall_tool_cache`。

        Args:
            hits: 有序语义命中序列。

        Returns:
            可写入 `recall_tool_cache.payload_json` 的字典。
        """
        return {
            "hits": [
                {
                    "kind": hit.kind.value,
                    "document_id": hit.document_id,
                    "revision": hit.revision,
                    "matched_entry_ids": list(hit.matched_entry_ids),
                    "matched_dates": [day.isoformat() for day in hit.matched_dates],
                    "matched_segments": list(hit.matched_segments),
                    "overview_matched": hit.overview_matched,
                }
                for hit in hits
            ],
        }

    @staticmethod
    def _parse_cached_hits(payload: Mapping[str, Any]) -> tuple[SemanticMemoryHit, ...]:
        """从跨回合缓存载荷中解析还原有序 `SemanticMemoryHit` 列表。

        Args:
            payload: 数据库缓存载荷字典。

        Returns:
            还原后的有序语义命中元组。
        """
        raw_hits = payload.get("hits") or ()
        return tuple(
            SemanticMemoryHit(
                kind=SemanticMemoryKind(item["kind"]),
                document_id=str(item["document_id"]),
                revision=int(item["revision"]),
                matched_entry_ids=tuple(str(eid) for eid in (item.get("matched_entry_ids") or ())),
                matched_dates=tuple(date.fromisoformat(day) for day in (item.get("matched_dates") or ())),
                matched_segments=tuple(int(seg) for seg in (item.get("matched_segments") or ())),
                overview_matched=bool(item.get("overview_matched", False)),
            )
            for item in raw_hits
        )
