"""执行 `expand` 工具的完整正文读取、超长切片续读与主题时间线展开逻辑。

- `daily`：支持按本轮 `#id` 或直接按 `date` 读取完整日记正文；超 8192 Token 时按切片游标续读。
- `event`：按本轮 `#id` 反查正式事件卡标识读取完整正文；超 8192 Token 时按切片游标续读。
- `topic`：按本轮 `#id`（主题概览或主题日块）与可选 `direction` 展开主题日块，
  在单页 15 块 / 8192 Token 内按时间顺序装页，复用 `TopicPageBuilder` 组装相邻阶段导航。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date
from typing import Any

from contracts.memory import (
    TopicTimelineRequest,
    DailyMemoryDetail,
    EventCardMemoryDetail,
    TopicTimelineDirection,
    TopicTimelinePage,
)
from shared.errors import InvalidInputError, NotFoundError
from shared.tokens import TokenCounter

from features.recall.config import RecallConfig
from features.recall.domain.cursor import RecallCursorTable
from ..domain.execution import MemoryToolContext, RecallToolExecution, ToolExecutionOutcome, ToolExecutionStatus
from ..domain.numbering import NumberedRecallItem, MemoryNumbering
from ..domain.tools import (
    ExpandArguments,
    MemoryKind,
    RecallItem,
    RecallPage,
    SelectionKind,
    TopicDirection,
)
from .base import MemoryToolHandler
from ..material_renderer import MemoryMaterialRenderer
from .budget import RecallTextBudget
from ..topic_page_builder import TopicPageBuilder

ReadSnapshotDaily = Callable[[str, int, str], Awaitable[DailyMemoryDetail]]
ReadSnapshotDailyByDate = Callable[[str, int, date], Awaitable[DailyMemoryDetail | None]]
ReadSnapshotEventCard = Callable[[str, int, str], Awaitable[EventCardMemoryDetail]]
ReadSnapshotTopicTimeline = Callable[[TopicTimelineRequest], Awaitable[TopicTimelinePage]]


class ExpandToolHandler(MemoryToolHandler):
    """处理 `expand` 工具的完整正文阅读与单个主题时间线日块展开。"""

    def __init__(
        self,
        *,
        read_daily: ReadSnapshotDaily,
        read_daily_by_date: ReadSnapshotDailyByDate,
        read_event_card: ReadSnapshotEventCard,
        read_topic_timeline: ReadSnapshotTopicTimeline,
        counter: TokenCounter,
        config: RecallConfig | None = None,
    ) -> None:
        """注入三类记忆的固定快照详情与时间线读取能力。

        Args:
            read_daily: 按日记文档标识读取固定快照日记详情。
            read_daily_by_date: 按日记日期直接读取固定快照日记详情。
            read_event_card: 按事件卡标识读取固定快照事件卡详情。
            read_topic_timeline: 读取固定快照主题时间线分页。
            counter: 本地分词计数器。
            config: 单页条数与 Token 预算配置。
        """
        super().__init__(counter=counter, config=config)
        self._read_daily = read_daily
        self._read_daily_by_date = read_daily_by_date
        self._read_event_card = read_event_card
        self._read_topic_timeline = read_topic_timeline

    async def run(
        self,
        context: MemoryToolContext,
        arguments: ExpandArguments,
        pending_tool_execution: RecallToolExecution,
    ) -> ToolExecutionOutcome:
        """根据目标类型展开完整正文或主题时间线。

        Args:
            context: 当前召回的角色、快照版本和临时编号表。
            arguments: 通过协议校验的展开参数。
            pending_tool_execution: 尚未填入执行结果的当前工具调用记录。

        Returns:
            包含 `RecallPage`、更新后编号表和轻量执行摘要的 `ToolExecutionOutcome`。
        """
        if arguments.kind is MemoryKind.DAILY:
            return await self._expand_daily(context, arguments, pending_tool_execution)
        if arguments.kind is MemoryKind.EVENT:
            return await self._expand_event(context, arguments, pending_tool_execution)
        return await self._expand_topic(context, arguments, pending_tool_execution)

    async def _expand_daily(
        self,
        context: MemoryToolContext,
        arguments: ExpandArguments,
        pending_tool_execution: RecallToolExecution,
    ) -> ToolExecutionOutcome:
        """按本轮编号或确切日期读取完整日记，超 8192 Token 时切片续读。

        Args:
            context: 当前工具执行上下文。
            arguments: 展开参数。
            pending_tool_execution: 待填入结果的工具调用记录。

        Returns:
            包含日记正文页与更新后编号表的 `ToolExecutionOutcome`。
        """
        # 1. 按日期直接查或通过编号表反查日记标识，读取固定快照下的完整日记。
        if arguments.date is not None:
            date_detail = await self._read_daily_by_date(
                context.character_id, context.snapshot_version, arguments.date,
            )
            # 按日期读取在当天没有日记时返回 None，要转成模型可读的纠正提示，
            # 否则异常会冲出工具执行器，使整次召回崩溃。
            if date_detail is None:
                raise NotFoundError(
                    f"{arguments.date.isoformat()} 没有日记。可用 list(kind=daily) 查看已有日期，"
                    "或用 keyword_search 按关键词查找。"
                )
            detail = date_detail
        else:
            resolved = self._resolve_or_raise(context.numbering, arguments.id, (SelectionKind.DAILY,))
            detail = await self._read_daily(
                context.character_id, context.snapshot_version, resolved.document_id,
            )

        # 2. 解析续读偏移（默认 0）并按 8192 Token 切出本片正文。
        query_binding = self._build_query_binding(arguments)
        char_offset = self._resolve_slice_offset(
            context.cursor_table, arguments.cursor, context.snapshot_version, query_binding,
        )
        full_text = MemoryMaterialRenderer.render_daily(detail, user_appellation=context.user_appellation)
        content, next_char_offset = RecallTextBudget.slice_text(
            full_text,
            self._counter,
            char_offset=char_offset,
            max_tokens=self._config.page_token_budget,
        )

        # 3. 复用或分配该日记的临时编号；若有剩余正文则签发切片续读短游标。
        item_id, updated_numbering = context.numbering.assign(
            kind=SelectionKind.DAILY,
            document_id=detail.document_id,
            revision=detail.revision,
            title=detail.title,
            acquire_date=detail.memory_date,
        )
        updated_cursor_table = context.cursor_table
        next_cursor = None
        hint = None
        if next_char_offset is not None:
            next_cursor, updated_cursor_table = self.issue_cursor(
                updated_cursor_table,
                cursor_kind="expand_slice",
                snapshot_version=context.snapshot_version,
                query_binding=query_binding,
                payload={"char_offset": next_char_offset},
            )
            hint = "日记正文超过单页预算，可保留原条件并传入 next_cursor 续读后文。"

        page = RecallPage(
            items=(RecallItem(
                id=item_id,
                kind=SelectionKind.DAILY,
                title=detail.title,
                content=content,
                date=detail.memory_date,
            ),),
            next_cursor=next_cursor,
            hint=hint,
        )
        brief = f"展开日记 {detail.memory_date.isoformat()}（#{item_id}）"
        return ToolExecutionOutcome(
            tool_execution=pending_tool_execution.with_result(
                status=ToolExecutionStatus.OK, result_brief=brief,
            ),
            item_numbering=updated_numbering,
            cursor_table=updated_cursor_table,
            result_page=page,
        )

    async def _expand_event(
        self,
        context: MemoryToolContext,
        arguments: ExpandArguments,
        pending_tool_execution: RecallToolExecution,
    ) -> ToolExecutionOutcome:
        """按本轮编号展开独立事件卡完整正文，超 8192 Token 时切片续读。

        Args:
            context: 当前工具执行上下文。
            arguments: 展开参数。
            pending_tool_execution: 待填入结果的工具调用记录。

        Returns:
            包含事件卡正文页与更新后编号表的 `ToolExecutionOutcome`。
        """
        # 1. 反查编号确认是独立事件卡，读取固定快照下的完整事件卡正文。
        resolved = self._resolve_or_raise(context.numbering, arguments.id, (SelectionKind.EVENT,))
        detail = await self._read_event_card(
            context.character_id, context.snapshot_version, resolved.document_id,
        )

        # 2. 解析续读偏移并按 8192 Token 切出本片正文。
        query_binding = self._build_query_binding(arguments)
        char_offset = self._resolve_slice_offset(
            context.cursor_table, arguments.cursor, context.snapshot_version, query_binding,
        )
        full_text = detail.document.render(user_appellation=context.user_appellation)
        content, next_char_offset = RecallTextBudget.slice_text(
            full_text,
            self._counter,
            char_offset=char_offset,
            max_tokens=self._config.page_token_budget,
        )

        # 3. 复用原编号；若有剩余正文则签发切片续读短游标。
        item_id, updated_numbering = context.numbering.assign(
            kind=SelectionKind.EVENT,
            document_id=detail.document_id,
            revision=detail.revision,
            title=detail.title,
            acquire_date=detail.acquire_date,
        )
        updated_cursor_table = context.cursor_table
        next_cursor = None
        hint = None
        if next_char_offset is not None:
            next_cursor, updated_cursor_table = self.issue_cursor(
                updated_cursor_table,
                cursor_kind="expand_slice",
                snapshot_version=context.snapshot_version,
                query_binding=query_binding,
                payload={"char_offset": next_char_offset},
            )
            hint = "事件卡正文超过单页预算，可保留原条件并传入 next_cursor 续读后文。"

        page = RecallPage(
            items=(RecallItem(
                id=item_id,
                kind=SelectionKind.EVENT,
                title=detail.title,
                content=content,
                date=detail.acquire_date,
            ),),
            next_cursor=next_cursor,
            hint=hint,
        )
        brief = f"展开独立事件《{detail.title}》（#{item_id}）"
        return ToolExecutionOutcome(
            tool_execution=pending_tool_execution.with_result(
                status=ToolExecutionStatus.OK, result_brief=brief,
            ),
            item_numbering=updated_numbering,
            cursor_table=updated_cursor_table,
            result_page=page,
        )

    async def _expand_topic(
        self,
        context: MemoryToolContext,
        arguments: ExpandArguments,
        pending_tool_execution: RecallToolExecution,
    ) -> ToolExecutionOutcome:
        """沿主题概览或日块展开单个主题的时间线日块，受 15 块 / 8192 Token 限制。

        Args:
            context: 当前工具执行上下文。
            arguments: 展开参数。
            pending_tool_execution: 待填入结果的工具调用记录。

        Returns:
            包含主题日块页、相邻阶段导航与更新后编号表的 `ToolExecutionOutcome`。
        """
        # 1. 反查编号确认是主题概览或主题日块；从概览进入时禁止直接传 direction。
        resolved = self._resolve_or_raise(
            context.numbering,
            arguments.id,
            (SelectionKind.TOPIC_OVERVIEW, SelectionKind.TOPIC_DAY),
        )
        if resolved.kind is SelectionKind.TOPIC_OVERVIEW and arguments.direction is not None:
            raise InvalidInputError("从主题概览展开时不能指定 direction，请先展开拿到具体日块编号再向前或向后翻阅。")

        # 2. 解析短游标中的日块偏移和超长单日块切片偏移，读取固定快照主题时间线页。
        query_binding = self._build_query_binding(arguments)
        offset = 0
        slice_char_offset = 0
        if arguments.cursor is not None:
            payload = self.resolve_cursor(
                context.cursor_table,
                arguments.cursor,
                cursor_kind="expand_topic",
                snapshot_version=context.snapshot_version,
                query_binding=query_binding,
            )
            offset = max(0, int(payload.get("offset", 0)))
            slice_char_offset = max(0, int(payload.get("char_offset", 0)))

        timeline_direction = None
        if arguments.direction is TopicDirection.BEFORE:
            timeline_direction = TopicTimelineDirection.BEFORE
        elif arguments.direction is TopicDirection.AFTER:
            timeline_direction = TopicTimelineDirection.AFTER

        request = TopicTimelineRequest(
            context.character_id,
            context.snapshot_version,
            resolved.document_id,
            anchor_date=resolved.acquire_date if resolved.kind is SelectionKind.TOPIC_DAY else None,
            direction=timeline_direction,
            offset=offset,
            limit=min(self._config.page_item_limit, 100),
        )
        timeline_page = await self._read_topic_timeline(request)

        # 3. 逐块渲染完整日块并装入 8192 Token 页预算；极端单块超限时切片续读。
        updated_numbering = context.numbering
        updated_cursor_table = context.cursor_table
        page_items: list[RecallItem] = []
        used_tokens = 0
        next_cursor: str | None = None
        hint: str | None = None
        blocks_consumed = 0

        for block_index, block in enumerate(timeline_page.day_blocks):
            rendered = block.render(timeline_page.title, user_appellation=context.user_appellation)

            # 只有首块允许切片。后续块放不下时留给下一页，避免同一游标跨两块续读。
            next_char = None
            if block_index == 0:
                rendered, next_char = RecallTextBudget.slice_text(
                    rendered,
                    self._counter,
                    char_offset=slice_char_offset,
                    max_tokens=self._config.page_token_budget,
                )

            cost = self._counter.count(rendered)
            if page_items and used_tokens + cost > self._config.page_token_budget:
                break
            item_id, updated_numbering = updated_numbering.assign(
                kind=SelectionKind.TOPIC_DAY,
                document_id=timeline_page.document_id,
                revision=timeline_page.revision,
                title=timeline_page.title,
                acquire_date=block.acquire_date,
                segment_index=block.segment_index,
            )
            page_items.append(RecallItem(
                id=item_id,
                kind=SelectionKind.TOPIC_DAY,
                title=timeline_page.title,
                content=rendered,
                date=block.acquire_date,
                segment_index=block.segment_index,
            ))
            used_tokens += cost
            if next_char is not None:
                # 锚点和日块序号都不动，只推进块内字符位置。
                next_cursor, updated_cursor_table = self.issue_cursor(
                    updated_cursor_table, cursor_kind="expand_topic",
                    snapshot_version=context.snapshot_version, query_binding=query_binding,
                    payload={"offset": offset, "char_offset": next_char},
                )
                hint = "该日块正文超过单页预算，可保留原条件并传入 next_cursor 续读后文。"
                break
            blocks_consumed += 1

        # 4. 若因 8192 Token 提前截页，补算实际剩余块数、日期范围与下一页短游标，再用 TopicPageBuilder 封装。
        adjusted_page = timeline_page
        if next_cursor is None:
            unconsumed_in_page = timeline_page.day_blocks[blocks_consumed:]
            total_remaining = timeline_page.remaining_count + len(unconsumed_in_page)
            if total_remaining > 0:
                next_offset = offset + blocks_consumed
                next_cursor, updated_cursor_table = self.issue_cursor(
                    updated_cursor_table,
                    cursor_kind="expand_topic",
                    snapshot_version=context.snapshot_version,
                    query_binding=query_binding,
                    payload={"offset": next_offset, "char_offset": 0},
                )
                unread_dates = [block.acquire_date for block in unconsumed_in_page]
                for boundary in (timeline_page.remaining_start_date, timeline_page.remaining_end_date):
                    if boundary is not None:
                        unread_dates.append(boundary)
                adjusted_page = replace(
                    timeline_page,
                    remaining_count=total_remaining,
                    remaining_start_date=min(unread_dates, default=None),
                    remaining_end_date=max(unread_dates, default=None),
                    next_offset=next_offset,
                )

        built_page = TopicPageBuilder.build(
            adjusted_page,
            items=tuple(page_items),
            next_cursor=next_cursor,
        )
        if hint is not None:
            built_page = replace(built_page, hint=hint)

        brief = f"展开主题《{timeline_page.title}》返回 {len(page_items)} 个日块"
        return ToolExecutionOutcome(
            tool_execution=pending_tool_execution.with_result(
                status=ToolExecutionStatus.OK, result_brief=brief,
            ),
            item_numbering=updated_numbering,
            cursor_table=updated_cursor_table,
            result_page=built_page,
        )

    @staticmethod
    def _resolve_or_raise(
        numbering: MemoryNumbering,
        item_id: int | None,
        allowed_kinds: tuple[SelectionKind, ...],
    ) -> NumberedRecallItem:
        """反查编号并核对材料类型是否匹配本次 `expand` 请求。

        Args:
            numbering: 本轮临时编号表。
            item_id: 模型传入的正整数编号。
            allowed_kinds: 本次展开允许的材料类型元组。

        Returns:
            通过校验的正式材料映射项。

        Raises:
            InvalidInputError: 编号未在本轮展示过或类型不匹配。
        """
        if item_id is None:
            raise InvalidInputError("请提供本轮展示过的正整数编号 id。")
        resolved = numbering.resolve(item_id)
        if resolved is None:
            raise InvalidInputError(f"编号 #{item_id} 未在本轮展示过，不能展开。")
        if resolved.kind not in allowed_kinds:
            raise InvalidInputError(
                f"编号 #{item_id} 的类型为 {resolved.kind.value}，与当前 expand 的 kind 不匹配。"
            )
        return resolved

    def _resolve_slice_offset(
        self,
        cursor_table: RecallCursorTable,
        raw_cursor: str | None,
        snapshot_version: int,
        query_binding: dict[str, Any],
    ) -> int:
        """解析超长正文切片续读短游标，未传游标时返回 0。

        Args:
            cursor_table: 当前轮次的短游标表。
            raw_cursor: 模型传回的短游标字符串。
            snapshot_version: 本轮固定的目录快照版本。
            query_binding: 游标绑定的查询条件字典。

        Returns:
            下一片正文的起始字符偏移。
        """
        if raw_cursor is None:
            return 0
        payload = self.resolve_cursor(
            cursor_table,
            raw_cursor,
            cursor_kind="expand_slice",
            snapshot_version=snapshot_version,
            query_binding=query_binding,
        )
        return max(0, int(payload.get("char_offset", 0)))

    @staticmethod
    def _build_query_binding(arguments: ExpandArguments) -> dict[str, Any]:
        """构造绑定到游标上的规范化展开条件，续读时校验目标未被切换。

        Args:
            arguments: 展开参数。

        Returns:
            包含目标类型、编号或日期及方向的查询条件字典。
        """
        return {
            "kind": arguments.kind.value,
            "id": arguments.id,
            "date": arguments.date.isoformat() if arguments.date else None,
            "direction": arguments.direction.value if arguments.direction else None,
        }
