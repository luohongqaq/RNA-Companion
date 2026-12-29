"""按快照目录顺序浏览日记、事件和主题。

模型只持有短游标。数据库页尚未读完时沿用本页起点，避免跳过预算外的记录。
"""

from collections.abc import Awaitable, Callable

from contracts.memory import (
    DailyMemoryDetail, DailyMemoryDetailPage, DateFilterKind, EventCardMemoryListItem,
    EventCardMemoryPage, SnapshotListRequest, TopicOverview, TopicOverviewPage,
)
from shared.pagination import SequentialPaginator
from shared.tokens import TokenCounter

from features.recall.config import RecallConfig
from ..domain.execution import MemoryToolContext, RecallToolExecution, ToolExecutionOutcome, ToolExecutionStatus
from ..domain.tools import ListArguments, MemoryKind, MemoryPreview, RecallItem, RecallPage, SelectionKind
from .base import MemoryToolHandler
from ..material_renderer import MemoryMaterialRenderer
from .budget import RecallTextBudget


class ListToolHandler(MemoryToolHandler):
    """读取日记正文、独立事件目录或时段主题概览。"""

    def __init__(
        self, *,
        list_daily_details: Callable[[SnapshotListRequest], Awaitable[DailyMemoryDetailPage]],
        list_event_cards: Callable[[SnapshotListRequest], Awaitable[EventCardMemoryPage]],
        list_topic_overviews: Callable[[SnapshotListRequest], Awaitable[TopicOverviewPage]],
        counter: TokenCounter, config: RecallConfig | None = None,
    ) -> None:
        """注入三种目录读取能力和页预算。

        Args:
            list_daily_details: 按归属日读取日记。
            list_event_cards: 按获知日读取事件目录。
            list_topic_overviews: 读取指定时段的主题概览。
            counter: 正文计数器。
            config: 数量和正文预算。
        """
        super().__init__(counter=counter, config=config)
        self._readers = {
            MemoryKind.DAILY: list_daily_details,
            MemoryKind.EVENT: list_event_cards,
            MemoryKind.TOPIC: list_topic_overviews,
        }

    async def run(
        self, context: MemoryToolContext, arguments: ListArguments, pending_tool_execution: RecallToolExecution,
    ) -> ToolExecutionOutcome:
        """按实际展示数量推进目录。

        Args:
            context: 本轮快照、编号和游标。
            arguments: 浏览条件。
            pending_tool_execution: 等待回填结果的工具调用。

        Returns:
            已编号的正文或目录及未读提示。
        """
        binding = {
            "kind": arguments.kind.value,
            "start_date": arguments.start_date.isoformat() if arguments.start_date else None,
            "end_date": arguments.end_date.isoformat() if arguments.end_date else None,
            "date_basis": arguments.date_basis.value,
        }
        position = {}
        if arguments.cursor:
            position = self.resolve_cursor(
                context.cursor_table, arguments.cursor, cursor_kind="list",
                snapshot_version=context.snapshot_version, query_binding=binding,
            )
        # 查询条件绑定原口径，数据库续页则沿用上一次实际返回的口径。
        request = SnapshotListRequest(
            context.character_id, context.snapshot_version, arguments.start_date, arguments.end_date,
            date_basis=DateFilterKind(position.get("basis", arguments.date_basis.value)),
            cursor=position.get("page_cursor"), limit=min(100, self._config.page_item_limit + 3),
        )
        page = await self._readers[arguments.kind](request)
        offset = position.get("consumed", 0)
        numbering = context.numbering
        items = []
        used = 0
        hints = []
        fallback = position.get("fallback")
        basis = request.date_basis
        if isinstance(page, TopicOverviewPage):
            basis = page.effective_date_basis
            fallback = page.fallback_reason or fallback
        if fallback:
            hints.append(fallback)

        # 整页只顺序消费，首项过长时切片，后续项装不下则留给下一页。
        for record in page.items[offset:]:
            if len(items) >= self._config.page_item_limit:
                break
            if isinstance(record, DailyMemoryDetail):
                kind, day = SelectionKind.DAILY, record.memory_date
                text = MemoryMaterialRenderer.render_daily(record, user_appellation=context.user_appellation)
            elif isinstance(record, EventCardMemoryListItem):
                kind, day = SelectionKind.EVENT, record.acquire_date
                text = MemoryMaterialRenderer.render_event_catalog(record)
            else:
                kind, day = SelectionKind.TOPIC_OVERVIEW, None
                text = MemoryMaterialRenderer.render_topic_overview(record)
            cost = self._counter.count(text)
            if used + cost > self._config.page_token_budget:
                if items:
                    break
                text, _ = RecallTextBudget.slice_text(
                    text, self._counter, char_offset=0, max_tokens=self._config.page_token_budget,
                )
                cost = self._counter.count(text)
                hints.append("首项超过页预算，已截短，可用 expand 展开。")
            overview = kind is SelectionKind.TOPIC_OVERVIEW
            item_id, numbering = numbering.assign(
                kind=kind, document_id=record.document_id, revision=record.revision, title=record.title,
                acquire_date=day, range_start_date=arguments.start_date if overview else None,
                range_end_date=arguments.end_date if overview else None,
            )
            items.append(RecallItem(id=item_id, kind=kind, title=record.title, content=text, date=day))
            used += cost

        consumed = offset + len(items)
        unread = page.items[consumed:]
        table = context.cursor_table
        cursor = remaining = None
        if unread or page.next_cursor:
            page_cursor, consumed = SequentialPaginator.advance(
                request.cursor, consumed, len(page.items), page.next_cursor,
            )
            cursor, table = self.issue_cursor(
                table, cursor_kind="list", snapshot_version=context.snapshot_version, query_binding=binding,
                payload={"page_cursor": page_cursor, "consumed": consumed, "basis": basis.value, "fallback": fallback},
            )
            remaining = self.build_remaining_materials(
                remaining_count=len(unread) + int(bool(page.next_cursor)),
                previews=tuple(self._preview(record) for record in unread[:3]), used_tokens=used,
            )
            if page.next_cursor:
                hints.append("剩余数为已知下限，可继续翻页。")
        return ToolExecutionOutcome(
            tool_execution=pending_tool_execution.with_result(
                status=ToolExecutionStatus.FALLBACK if fallback else ToolExecutionStatus.OK,
                result_brief=f"浏览 {arguments.kind.value} 返回 {len(items)} 条",
            ),
            item_numbering=numbering, cursor_table=table,
            result_page=RecallPage(items=tuple(items), next_cursor=cursor, remaining=remaining,
                                   hint="；".join(hints) or None),
        )

    @staticmethod
    def _preview(record: DailyMemoryDetail | EventCardMemoryListItem | TopicOverview) -> MemoryPreview:
        """为未读记录提取无编号的日期与标题线索。"""
        if isinstance(record, TopicOverview):
            return MemoryPreview(
                kind=MemoryKind.TOPIC, title=record.title, start_date=record.earliest_progress_date,
                end_date=record.latest_progress_date, block_count=record.matched_block_count,
            )
        if isinstance(record, DailyMemoryDetail):
            kind, day = MemoryKind.DAILY, record.memory_date
        else:
            kind, day = MemoryKind.EVENT, record.acquire_date
        return MemoryPreview(kind=kind, title=record.title, start_date=day, end_date=day)
