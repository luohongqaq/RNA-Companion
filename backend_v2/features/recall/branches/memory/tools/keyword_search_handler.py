"""在固定快照中合并日记、独立事件与主题日块的字面命中。

每路只读取一个有界数据库页，已展示的材料按稳定标识排除。只有首页三路都没有
匹配时才允许转入语义检索，续页沿用原查询和模式。
"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date
from typing import Any

from contracts.memory import (
    DailyMemoryDetail, DailyMemoryDetailPage, DateFilterKind, EventCardMemoryDetail,
    EventCardMemorySearchPage, KeywordSearchRequest, TopicDayBlockMatch, TopicDayBlockSearchPage,
)
from shared.errors import InvalidInputError
from shared.pagination import RankedPaginator
from shared.tokens import TokenCounter

from features.recall.config import RecallConfig
from ..domain.execution import MemoryToolContext, RecallToolExecution, ToolExecutionOutcome, ToolExecutionStatus
from ..domain.search import KeywordSourcePage, SearchMaterial
from ..domain.tools import (
    DateBasis, KeywordSearchArguments, MemoryKind, MemoryPreview, RecallItem, RecallPage,
    SelectionKind, SemanticSearchArguments,
)
from .base import MemoryToolHandler
from ..material_renderer import MemoryMaterialRenderer
from .budget import RecallTextBudget
from .semantic_search_handler import SemanticSearchToolHandler


class KeywordSearchToolHandler(MemoryToolHandler):
    """按日期合并字面命中，再为本页分配不同文档的展示机会。"""

    def __init__(
        self, *,
        search_dailies: Callable[[KeywordSearchRequest], Awaitable[DailyMemoryDetailPage]],
        search_event_cards: Callable[[KeywordSearchRequest], Awaitable[EventCardMemorySearchPage]],
        search_topic_day_blocks: Callable[[KeywordSearchRequest], Awaitable[TopicDayBlockSearchPage]],
        counter: TokenCounter, config: RecallConfig | None = None,
        semantic_fallback_handler: SemanticSearchToolHandler | None = None,
    ) -> None:
        """注入三路关键词查询和可选的语义兜底。

        Args:
            search_dailies: 日记正文检索。
            search_event_cards: 独立事件检索。
            search_topic_day_blocks: 主题日块检索。
            counter: 正文计数器。
            config: 页预算与分组目标。
            semantic_fallback_handler: 字面无命中时使用的语义工具。
        """
        super().__init__(counter=counter, config=config)
        self._readers = {
            MemoryKind.DAILY: search_dailies,
            MemoryKind.EVENT: search_event_cards,
            MemoryKind.TOPIC: search_topic_day_blocks,
        }
        self._semantic_fallback_handler = semantic_fallback_handler

    async def run(
        self, context: MemoryToolContext, arguments: KeywordSearchArguments,
        pending_tool_execution: RecallToolExecution,
    ) -> ToolExecutionOutcome:
        """恢复各路位置，合并并展示本页材料。

        Args:
            context: 本轮快照、编号表和游标表。
            arguments: 模型指定的查询条件。
            pending_tool_execution: 待记录结果的工具调用。

        Returns:
            选材预览、下一页导航和更新后的编号表。
        """
        binding = {
            "literal_terms": [term.strip().lower() for term in arguments.literal_terms],
            "kinds": sorted(kind.value for kind in arguments.kinds),
            "start_date": arguments.start_date.isoformat() if arguments.start_date else None,
            "end_date": arguments.end_date.isoformat() if arguments.end_date else None,
            "date_basis": arguments.date_basis.value,
        }
        position = {}
        if arguments.cursor:
            position = self.resolve_cursor(
                context.cursor_table, arguments.cursor, cursor_kind="keyword_search",
                snapshot_version=context.snapshot_version, query_binding=binding,
            )
        semantic_kinds = tuple(kind for kind in arguments.kinds if kind is not MemoryKind.DAILY)
        if position.get("mode") == "semantic_fallback":
            return await self._fallback(context, arguments, pending_tool_execution, binding, semantic_kinds, position)

        # 首次打开所有指定来源。后续只打开仍有未读项的来源，各自保持实际日期口径。
        sources = position.get("sources", {kind.value: {} for kind in arguments.kinds})
        candidates = []
        pages = {}
        hints = []
        for source, state in sources.items():
            kind = MemoryKind(source)
            request = KeywordSearchRequest(
                context.character_id, context.snapshot_version, arguments.start_date, arguments.end_date,
                literal_terms=arguments.literal_terms, cursor=state.get("cursor"),
                date_basis=DateFilterKind(state.get("basis", arguments.date_basis.value)),
                limit=min(100, self._config.page_item_limit + 3),
            )
            page = await self._readers[kind](request)
            fallback = state.get("fallback")
            basis = request.date_basis
            if kind is not MemoryKind.DAILY:
                basis = page.effective_date_basis
                fallback = page.fallback_reason or fallback
            if fallback:
                hints.append(fallback)
            shown = set(state.get("shown", ()))
            unread = []
            for record in page.items:
                material = self._material(kind, record, context.user_appellation)
                if material.record_key() not in shown:
                    unread.append(material)
            candidates.extend(unread)
            pages[source] = KeywordSourcePage(
                cursor=request.cursor, next_cursor=page.next_cursor, basis=DateBasis(basis.value),
                fallback=fallback, shown=frozenset(shown), unread=tuple(unread),
            )

        if not candidates and not arguments.cursor and semantic_kinds and self._semantic_fallback_handler:
            return await self._fallback(context, arguments, pending_tool_execution, binding, semantic_kinds, position)

        # 只在当前候选池内比较日期。不同来源补页后排序会改变，不能用排序下标去重。
        candidates.sort(key=lambda item: (item.acquire_date or date.min, item.document_id, item.kind), reverse=True)
        selected = RankedPaginator.select(
            candidates, group_key=SearchMaterial.group_key, cost=lambda item: self._counter.count(item.content),
            limit=self._config.page_item_limit, distinct_target=self._config.semantic_page_distinct_memory_docs,
            budget=self._config.page_token_budget,
        )
        numbering = context.numbering
        items = []
        used = 0
        for material in selected:
            item_id, numbering = numbering.assign(
                kind=material.kind, document_id=material.document_id, revision=material.revision,
                title=material.title, acquire_date=material.acquire_date, segment_index=material.segment_index,
            )
            items.append(RecallItem(
                id=item_id, kind=material.kind, title=material.title, content=material.content,
                date=material.acquire_date, segment_index=material.segment_index,
            ))
            used += self._counter.count(material.content)

        # 一路读完本页才推进其数据库游标，同时丢弃该页的已读集合，避免随历史长度增长。
        selected_keys = {item.record_key() for item in selected}
        next_sources = {}
        for source, source_page in pages.items():
            next_position = source_page.advance(selected_keys)
            if next_position is not None:
                next_sources[source] = next_position
        table = context.cursor_table
        cursor = remaining = None
        status = ToolExecutionStatus.FALLBACK if hints else ToolExecutionStatus.OK
        if next_sources:
            cursor, table = self.issue_cursor(
                table, cursor_kind="keyword_search", snapshot_version=context.snapshot_version,
                query_binding=binding, payload={"sources": next_sources},
            )
            leftover = [item for item in candidates if item.record_key() not in selected_keys]
            more = sum(bool(page.next_cursor) for page in pages.values())
            if more:
                hints.append("剩余数为已知下限，可继续翻页。")
            remaining = self.build_remaining_materials(
                remaining_count=len(leftover) + more, used_tokens=used,
                previews=tuple(MemoryPreview(
                    kind=MemoryKind.TOPIC if item.kind is SelectionKind.TOPIC_DAY else MemoryKind(item.kind.value),
                    title=item.title, start_date=item.acquire_date, end_date=item.acquire_date,
                ) for item in leftover[:3]),
            )
        if any(item.truncated for item in selected):
            hints.append("部分预览已截短，可用 expand 阅读正文。")
        return ToolExecutionOutcome(
            tool_execution=pending_tool_execution.with_result(status=status, result_brief=f"关键词命中 {len(items)} 份"),
            item_numbering=numbering, cursor_table=table,
            result_page=RecallPage(items=tuple(items), next_cursor=cursor, remaining=remaining,
                                   hint="；".join(dict.fromkeys(hints)) or None),
        )

    def _material(
        self, kind: MemoryKind, record: DailyMemoryDetail | EventCardMemoryDetail | TopicDayBlockMatch,
        appellation: str,
    ) -> SearchMaterial:
        """把日记、事件或单个日块转换为同一份有界预览。"""
        segment = None
        if kind is MemoryKind.DAILY:
            selection, day = SelectionKind.DAILY, record.memory_date
            text = MemoryMaterialRenderer.render_daily(record, user_appellation=appellation)
        elif kind is MemoryKind.EVENT:
            selection, day = SelectionKind.EVENT, record.acquire_date
            text = record.document.render(user_appellation=appellation)
        else:
            selection, day = SelectionKind.TOPIC_DAY, record.day_block.acquire_date
            segment = record.day_block.segment_index
            text = record.day_block.render(record.title, user_appellation=appellation)
        preview, truncated = RecallTextBudget.clip_preview(text, self._counter)
        preview, continuation = RecallTextBudget.slice_text(
            preview, self._counter, char_offset=0, max_tokens=self._config.page_token_budget,
        )
        return SearchMaterial(
            record.document_id, record.revision, selection, record.title, day, preview,
            truncated or continuation is not None, segment,
        )

    async def _fallback(
        self, context: MemoryToolContext, arguments: KeywordSearchArguments, pending: RecallToolExecution,
        binding: dict[str, Any], kinds: tuple[MemoryKind, ...], position: dict[str, Any],
    ) -> ToolExecutionOutcome:
        """从关键词工具继续语义查询，保持原查询条件与已展示位置。"""
        if self._semantic_fallback_handler is None:
            raise InvalidInputError("语义检索不可用，请重新查询。")
        query = SemanticSearchArguments(
            query=" ".join(arguments.literal_terms), kinds=kinds, start_date=arguments.start_date,
            end_date=arguments.end_date, date_basis=arguments.date_basis, reason=arguments.reason,
        )
        outcome = await self._semantic_fallback_handler.run_as_fallback(
            context, query, pending, cursor_kind="keyword_search", query_binding=binding,
            shown_keys=set(position.get("shown_keys", ())), extra_cursor_payload={"mode": "semantic_fallback"},
        )
        page = outcome.result_page or RecallPage()
        notice = "字面词未找到精确匹配，已自动执行语义检索返回相关候选。"
        return replace(
            outcome, result_page=replace(page, hint=notice + (page.hint or "")),
            tool_execution=pending.with_result(
                status=ToolExecutionStatus.FALLBACK, result_brief=f"字面词无命中，已自动转语义检索返回 {len(page.items)} 份预览",
            ),
        )
