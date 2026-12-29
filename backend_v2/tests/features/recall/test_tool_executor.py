"""覆盖 09.4 五个选材工具执行器、临时编号表、两轮展示预算与交卷校验的单元测试。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from contracts.memory import (
    DailyMemoryContent,
    DailyMemoryDetail,
    DailyMemoryDetailPage,
    DailyMomentView,
    EventCardEntryView,
    EventCardMemoryContent,
    EventCardMemoryDetail,
    EventCardMemoryListItem,
    EventCardMemoryPage,
    EventCardMemorySearchPage,
    SemanticMemoryHit,
    SemanticMemoryKind,
    TopicCurrentStateView,
    TopicDayBlock,
    TopicDayBlockMatch,
    TopicDayBlockSearchPage,
    TopicEntryView,
    TopicMemoryContent,
    TopicMemoryDetail,
    TopicOverview,
    TopicOverviewPage,
    TopicSegmentPreview,
    TopicTimelinePage,
)
from features.recall.config import RecallConfig
from features.recall.branches.memory.domain.execution import MemoryToolContext, ToolExecutionStatus
from features.recall.branches.memory.domain.numbering import MemoryNumbering
from features.recall.branches.memory.domain.search import RecallToolCacheRecord
from features.recall.domain.selection import RecallReason
from features.recall.branches.memory.domain.tools import SelectionKind
from features.recall.branches.memory.material_reader import RecallMaterialReader
from features.recall.branches.memory.tools.executor import MemoryToolExecutor
from features.recall.branches.memory.tools.expand_handler import ExpandToolHandler
from features.recall.branches.memory.tools.finish_handler import FinishSelectionToolHandler
from features.recall.branches.memory.tools.keyword_search_handler import KeywordSearchToolHandler
from features.recall.branches.memory.tools.list_handler import ListToolHandler
from features.recall.branches.memory.tools.semantic_search_handler import SemanticSearchToolHandler


_NOW = datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc)


class _CharCounter:
    """测试用确定性分词计数器：1 字符 = 1 Token，便于精确校验预算边界。"""

    def count(self, text: str) -> int:
        return len(text)

    def find_prefix_end(self, text: str, max_tokens: int) -> int:
        return min(len(text), max(0, max_tokens))


def _daily_detail(doc_id: str, day: date, title: str, body: str) -> DailyMemoryDetail:
    return DailyMemoryDetail(
        document_id=doc_id,
        character_id="char_1",
        memory_date=day,
        title=title,
        revision=1,
        updated_at=_NOW,
        document=DailyMemoryContent(
            memory_date=day,
            title=title,
            memorable_moments=(DailyMomentView(kind="moment", text=body),),
        ),
    )


def _event_detail(doc_id: str, day: date, title: str, statement: str) -> EventCardMemoryDetail:
    return EventCardMemoryDetail(
        document_id=doc_id,
        character_id="char_1",
        title=title,
        acquire_date=day,
        revision=1,
        updated_at=_NOW,
        document=EventCardMemoryContent(
            name=title,
            acquire_date=day,
            entries=(EventCardEntryView(
                entry_id=f"{doc_id}-e1",
                kind="event",
                actor="user",
                statement=statement,
                acquire_time=day,
            ),),
        ),
    )


def _topic_day_block(day: date, statement: str, *, segment_index: int | None = 1) -> TopicDayBlock:
    return TopicDayBlock(
        acquire_date=day,
        segment_index=segment_index,
        segment_title="推进阶段",
        entries=(TopicEntryView(
            entry_id=f"te-{day.isoformat()}",
            kind="event",
            actor="user",
            statement=statement,
            acquire_time=day,
        ),),
    )


def _topic_detail(doc_id: str, title: str, days: list[tuple[date, str]]) -> TopicMemoryDetail:
    entries = tuple(
        TopicEntryView(
            entry_id=f"{doc_id}-{day.isoformat()}",
            kind="event",
            actor="user",
            statement=stmt,
            acquire_time=day,
        )
        for day, stmt in days
    )
    return TopicMemoryDetail(
        document_id=doc_id,
        character_id="char_1",
        title=title,
        revision=2,
        updated_at=_NOW,
        document=TopicMemoryContent(
            topic=title,
            topic_identity=f"{title}相关经历",
            current_state=TopicCurrentStateView(text="持续推进中", source_entry_ids=()),
            entries=entries,
        ),
    )


def _build_executor(
    *,
    config: RecallConfig | None = None,
    search_memories=None,
    material_reader: RecallMaterialReader | None = None,
    read_tool_cache=None,
    save_tool_cache=None,
    search_dailies=None,
    search_event_cards=None,
    search_topic_day_blocks=None,
    list_daily_details=None,
    list_event_cards=None,
    list_topic_overviews=None,
    read_daily=None,
    read_daily_by_date=None,
    read_event_card=None,
    read_topic_timeline=None,
    enable_keyword_semantic_fallback: bool = False,
) -> MemoryToolExecutor:
    counter = _CharCounter()
    cfg = config or RecallConfig()
    reader = material_reader or RecallMaterialReader(AsyncMock(), AsyncMock(), counter)
    semantic_handler = SemanticSearchToolHandler(
        search_memories=search_memories or AsyncMock(return_value=()),
        material_reader=reader,
        counter=counter,
        config=cfg,
        read_tool_cache=read_tool_cache,
        save_tool_cache=save_tool_cache,
    )
    return MemoryToolExecutor(
        semantic_search_handler=semantic_handler,
        keyword_search_handler=KeywordSearchToolHandler(
            search_dailies=search_dailies or AsyncMock(return_value=DailyMemoryDetailPage(items=(), next_cursor=None)),
            search_event_cards=search_event_cards or AsyncMock(return_value=EventCardMemorySearchPage(items=(), next_cursor=None)),
            search_topic_day_blocks=search_topic_day_blocks or AsyncMock(return_value=TopicDayBlockSearchPage(items=(), next_cursor=None)),
            counter=counter,
            config=cfg,
            semantic_fallback_handler=semantic_handler if enable_keyword_semantic_fallback else None,
        ),
        list_handler=ListToolHandler(
            list_daily_details=list_daily_details or AsyncMock(return_value=DailyMemoryDetailPage(items=(), next_cursor=None)),
            list_event_cards=list_event_cards or AsyncMock(return_value=EventCardMemoryPage(items=(), next_cursor=None)),
            list_topic_overviews=list_topic_overviews or AsyncMock(return_value=TopicOverviewPage(items=(), next_cursor=None)),
            counter=counter,
            config=cfg,
        ),
        expand_handler=ExpandToolHandler(
            read_daily=read_daily or AsyncMock(),
            read_daily_by_date=read_daily_by_date or AsyncMock(),
            read_event_card=read_event_card or AsyncMock(),
            read_topic_timeline=read_topic_timeline or AsyncMock(),
            counter=counter,
            config=cfg,
        ),
        finish_handler=FinishSelectionToolHandler(config=cfg),
    )


def test_recall_numbering_assigns_reuses_and_isolates_overview_ranges() -> None:
    numbering = MemoryNumbering()
    id1, numbering = numbering.assign(
        kind=SelectionKind.TOPIC_DAY,
        document_id="topic_1",
        revision=2,
        title="暑期实习",
        acquire_date=date(2026, 8, 25),
        segment_index=1,
    )
    # 同一主题日块再次出现必须复用原编号 #1。
    id1_again, numbering = numbering.assign(
        kind=SelectionKind.TOPIC_DAY,
        document_id="topic_1",
        revision=2,
        title="暑期实习",
        acquire_date=date(2026, 8, 25),
        segment_index=1,
    )
    assert id1 == 1 and id1_again == 1

    # 同一主题不同查询日期范围的概览应分配不同编号，避免混用。
    id2, numbering = numbering.assign(
        kind=SelectionKind.TOPIC_OVERVIEW,
        document_id="topic_1",
        revision=2,
        title="暑期实习",
        range_start_date=date(2026, 8, 1),
        range_end_date=date(2026, 8, 15),
    )
    id3, numbering = numbering.assign(
        kind=SelectionKind.TOPIC_OVERVIEW,
        document_id="topic_1",
        revision=2,
        title="暑期实习",
        range_start_date=date(2026, 8, 16),
        range_end_date=date(2026, 8, 31),
    )
    assert (id2, id3) == (2, 3)
    assert numbering.resolve(2) is not None
    assert numbering.resolve(2).range_end_date == date(2026, 8, 15)
    assert numbering.resolve(99) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["list", "keyword_search"])
async def test_deep_pagination_keeps_unconsumed_rows(tool):
    """数据库有百余条记录、单页又受正文预算限制时，翻到底不能漏读或重读。"""
    records = tuple(
        _daily_detail(str(index), date(2026, 8, 1) - timedelta(days=index), f"日记{index}", "实习" * 25)
        for index in range(117)
    )
    starts = []

    async def read_page(request):
        assert 1 <= request.limit <= 100
        start = int(request.cursor or 0)
        starts.append(start)
        end = start + request.limit
        return DailyMemoryDetailPage(
            items=records[start:end], next_cursor=str(end) if end < len(records) else None,
        )

    executor = _build_executor(
        config=RecallConfig(page_token_budget=230, page_item_limit=15),
        list_daily_details=read_page, search_dailies=read_page,
    )
    context = MemoryToolContext(character_id="char_1", snapshot_version=4, numbering=MemoryNumbering())
    arguments = {"kind": "daily"} if tool == "list" else {"kinds": ["daily"], "literal_terms": ["实习"]}
    titles = []
    for page_index in range(118):
        result = await executor.execute(
            context, tool_call_id=str(page_index), tool_name=tool,
            raw_arguments=json.dumps(dict(arguments, reason="核查全部实习记录")),
        )
        page = result.result_page
        assert page.items and not page.errors
        titles.extend(item.title for item in page.items)
        if not page.next_cursor:
            break
        arguments["cursor"] = page.next_cursor
        context = replace(context, numbering=result.item_numbering, cursor_table=result.cursor_table)
    assert max(starts) > 0
    assert titles == [record.title for record in records]


@pytest.mark.asyncio
async def test_semantic_topic_overview_can_be_selected_without_a_day() -> None:
    """概览可直接交卷，不能凭空分配获知日。"""
    topic = _topic_detail("topic_a", "实习", [(date(2026, 8, 25), "到岗")])
    overview = SemanticMemoryHit(SemanticMemoryKind.TOPIC, "topic_a", 2, (), (), (), True)
    executor = _build_executor(
        config=RecallConfig(),
        search_memories=AsyncMock(return_value=(overview,)),
        material_reader=RecallMaterialReader(AsyncMock(), AsyncMock(return_value=topic), _CharCounter()),
    )
    context = MemoryToolContext(character_id="char_1", snapshot_version=4, numbering=MemoryNumbering())
    result = await executor.execute(
        context, tool_call_id="search", tool_name="semantic_search",
        raw_arguments=json.dumps({"query": "实习", "reason": "了解现状"}),
    )
    item, = result.result_page.items
    assert item.date is None
    submission = await executor.execute(
        MemoryToolContext(character_id="char_1", snapshot_version=4, numbering=result.item_numbering),
        tool_call_id="submit", tool_name="finish_selection",
        raw_arguments=json.dumps({
            "reason_code": "selected",
            "selected": [{"kind": "topic_overview", "id": item.id, "reason": "实习现状"}],
            "unresolved": [],
        }),
    )
    assert submission.final_selection.selected[0].kind == SelectionKind.TOPIC_OVERVIEW


@pytest.mark.asyncio
async def test_semantic_search_two_round_pagination_and_cross_turn_cache() -> None:
    # 构造 5 条语义命中：Topic A 有 3 个日块，Topic B 有 1 个日块，Event C 有 1 张卡。
    topic_a = _topic_detail("topic_a", "暑期实习", [
        (date(2026, 8, 25), "实习第 1 天"),
        (date(2026, 8, 26), "实习第 2 天"),
        (date(2026, 8, 27), "实习第 3 天"),
    ])
    topic_b = _topic_detail("topic_b", "个人网站", [(date(2026, 8, 24), "部署博客")])
    event_c = _event_detail("event_c", date(2026, 8, 23), "复测收音", "用外接麦克风成功收音")

    hits = (
        SemanticMemoryHit(SemanticMemoryKind.TOPIC, "topic_a", 2, ("topic_a-2026-08-25",), (date(2026, 8, 25),), (1,), False),
        SemanticMemoryHit(SemanticMemoryKind.TOPIC, "topic_a", 2, ("topic_a-2026-08-26",), (date(2026, 8, 26),), (1,), False),
        SemanticMemoryHit(SemanticMemoryKind.TOPIC, "topic_a", 2, ("topic_a-2026-08-27",), (date(2026, 8, 27),), (1,), False),
        SemanticMemoryHit(SemanticMemoryKind.TOPIC, "topic_b", 2, ("topic_b-2026-08-24",), (date(2026, 8, 24),), (1,), False),
        SemanticMemoryHit(SemanticMemoryKind.EVENT, "event_c", 1, ("event_c-e1",), (date(2026, 8, 23),), (), False),
    )

    search_mock = AsyncMock(return_value=hits)
    topics = {"topic_a": topic_a, "topic_b": topic_b}
    material_reader = RecallMaterialReader(
        AsyncMock(return_value=event_c),
        AsyncMock(side_effect=lambda _c, _v, doc_id: topics[doc_id]),
        _CharCounter(),
    )

    cache_store: dict[tuple[str, int, str, str], RecallToolCacheRecord] = {}

    async def read_cache(cid, ver, tool, args):
        return cache_store.get((cid, ver, tool, RecallToolCacheRecord.compute_args_hash(args)))

    async def save_cache(cid, ver, tool, args, payload):
        h = RecallToolCacheRecord.compute_args_hash(args)
        entry = RecallToolCacheRecord(
            character_id=cid, snapshot_version=ver, tool_name=tool,
            args_hash=h, arguments=dict(args), payload=dict(payload),
        )
        cache_store[(cid, ver, tool, h)] = entry
        return entry

    # 每页最多 3 份，第一轮不同文档目标 3 份 → 第 1 页必须覆盖 A(25日)、B(24日)、C(23日)，把 A 的另外两天留到第 2 页。
    executor = _build_executor(
        config=RecallConfig(
            page_item_limit=3,
            semantic_page_distinct_memory_docs=3,
            page_token_budget=8192,
        ),
        search_memories=search_mock,
        material_reader=material_reader,
        read_tool_cache=read_cache,
        save_tool_cache=save_cache,
    )

    ctx = MemoryToolContext(character_id="char_1", snapshot_version=4, numbering=MemoryNumbering())
    args = json.dumps({"query": "实习进展", "reason": "核对近期进展"}, ensure_ascii=False)
    page1_outcome = await executor.execute(ctx, tool_call_id="c1", tool_name="semantic_search", raw_arguments=args)

    assert page1_outcome.tool_execution.status is ToolExecutionStatus.OK
    assert page1_outcome.result_page is not None
    assert [(item.title, item.date) for item in page1_outcome.result_page.items] == [
        ("暑期实习", date(2026, 8, 25)),
        ("个人网站", date(2026, 8, 24)),
        ("复测收音", date(2026, 8, 23)),
    ]
    assert [item.id for item in page1_outcome.result_page.items] == [1, 2, 3]
    assert page1_outcome.result_page.remaining is not None
    assert page1_outcome.result_page.remaining.remaining_count == 2
    assert page1_outcome.result_page.next_cursor == "c1"
    assert search_mock.await_count == 1

    # 翻第 2 页：命中缓存不重跑精排，剔除第 1 页已展示项，展示剩下的 A(26日) 和 A(27日)。
    ctx2 = MemoryToolContext(
        character_id="char_1",
        snapshot_version=4,
        numbering=page1_outcome.item_numbering,
        cursor_table=page1_outcome.cursor_table,
    )
    args2 = json.dumps(
        {"query": "实习进展", "reason": "继续翻页", "cursor": page1_outcome.result_page.next_cursor},
        ensure_ascii=False,
    )
    page2_outcome = await executor.execute(ctx2, tool_call_id="c2", tool_name="semantic_search", raw_arguments=args2)

    assert search_mock.await_count == 1
    assert "命中缓存" in page2_outcome.tool_execution.result_brief
    assert page2_outcome.result_page is not None
    assert [(item.title, item.date) for item in page2_outcome.result_page.items] == [
        ("暑期实习", date(2026, 8, 26)),
        ("暑期实习", date(2026, 8, 27)),
    ]
    assert [item.id for item in page2_outcome.result_page.items] == [4, 5]
    assert page2_outcome.result_page.next_cursor is None

    # 查询词相同，类型或日期口径不同，也必须单独检索。
    for filters in ({"kinds": ["event"]}, {"start_date": "2026-08-24"},
                    {"start_date": "2026-08-24", "date_basis": "occurrence"}):
        await executor.execute(
            ctx, tool_call_id="filtered", tool_name="semantic_search",
            raw_arguments=json.dumps({**json.loads(args), **filters}),
        )
    assert search_mock.await_count == 4

    # 清除缓存并颠倒排名。即使 A 的另外两天换了位置，也只能展示它们。
    cache_store.clear()
    search_mock.return_value = tuple(reversed(hits))
    reordered = await executor.execute(ctx2, tool_call_id="reranked", tool_name="semantic_search", raw_arguments=args2)
    assert search_mock.await_count == 5
    assert [item.date for item in reordered.result_page.items] == [date(2026, 8, 27), date(2026, 8, 26)]

    # 修改 query 却带着旧游标，应返回可纠正错误。
    bad_args = json.dumps(
        {"query": "换个查询词", "reason": "误用游标", "cursor": page1_outcome.result_page.next_cursor},
        ensure_ascii=False,
    )
    bad_outcome = await executor.execute(ctx2, tool_call_id="c3", tool_name="semantic_search", raw_arguments=bad_args)
    assert bad_outcome.tool_execution.status is ToolExecutionStatus.ERROR
    assert bad_outcome.result_page is not None and bad_outcome.result_page.errors


@pytest.mark.asyncio
async def test_keyword_search_fallback_hint_and_list_daily_long_slice() -> None:
    daily_long = _daily_detail("daily_1", date(2026, 8, 25), "很长的一天", "记录" * 120)
    topic_match = TopicDayBlockMatch(
        document_id="topic_1",
        title="停电排查",
        revision=1,
        day_block=_topic_day_block(date(2026, 8, 24), "按获知日找到的停电记录"),
    )

    executor = _build_executor(
        config=RecallConfig(page_token_budget=120, page_item_limit=15),
        search_topic_day_blocks=AsyncMock(return_value=TopicDayBlockSearchPage(
            items=(topic_match,),
            next_cursor=None,
            fallback_reason="发生日无命中，已按获知日兜底返回。",
        )),
        list_daily_details=AsyncMock(return_value=DailyMemoryDetailPage(items=(daily_long,), next_cursor=None)),
        list_event_cards=AsyncMock(return_value=EventCardMemoryPage(
            items=(EventCardMemoryListItem("ev_1", date(2026, 8, 22), "外接麦克风", 1, _NOW),),
            next_cursor=None,
        )),
        list_topic_overviews=AsyncMock(return_value=TopicOverviewPage(
            items=(TopicOverview(
                document_id="topic_1",
                title="停电排查",
                revision=1,
                topic_identity="排查跳闸原因",
                current_state_text="已换空开",
                latest_progress_date=date(2026, 8, 24),
                earliest_progress_date=date(2026, 8, 20),
                matched_block_count=3,
                segment_titles=("排查阶段",),
                updated_at=_NOW,
            ),),
            next_cursor=None,
        )),
    )

    ctx = MemoryToolContext(character_id="char_1", snapshot_version=3, numbering=MemoryNumbering())

    # 1. keyword_search 发生日兜底应标记 FALLBACK 并带出 hint。
    kw_outcome = await executor.execute(
        ctx,
        tool_call_id="kw1",
        tool_name="keyword_search",
        raw_arguments=json.dumps({
            "literal_terms": ["停电"],
            "kinds": ["topic"],
            "date_basis": "occurrence",
            "start_date": "2026-08-24",
            "reason": "查停电",
        }, ensure_ascii=False),
    )
    assert kw_outcome.tool_execution.status is ToolExecutionStatus.FALLBACK
    assert kw_outcome.result_page is not None
    assert kw_outcome.result_page.hint is not None and "获知日兜底" in kw_outcome.result_page.hint
    assert len(kw_outcome.result_page.items) == 1

    # 2. list(daily) 单篇超过页预算（120 Token）时切前段不返回空页。
    list_daily = await executor.execute(
        ctx,
        tool_call_id="l1",
        tool_name="list",
        raw_arguments=json.dumps({"kind": "daily", "reason": "看日记"}, ensure_ascii=False),
    )
    assert list_daily.result_page is not None
    assert len(list_daily.result_page.items) == 1
    assert len(list_daily.result_page.items[0].content) <= 120
    assert list_daily.result_page.hint is not None and "expand" in list_daily.result_page.hint

    # 3. list(topic) 返回主题概览并记录日期范围。
    list_topic = await executor.execute(
        ctx,
        tool_call_id="l2",
        tool_name="list",
        raw_arguments=json.dumps({
            "kind": "topic",
            "start_date": "2026-08-01",
            "end_date": "2026-08-31",
            "reason": "盘点八月主题",
        }, ensure_ascii=False),
    )
    assert list_topic.result_page is not None
    assert list_topic.result_page.items[0].kind is SelectionKind.TOPIC_OVERVIEW
    resolved_overview = list_topic.item_numbering.resolve(list_topic.result_page.items[0].id)
    assert resolved_overview is not None
    assert resolved_overview.range_start_date == date(2026, 8, 1)
    assert resolved_overview.range_end_date == date(2026, 8, 31)


@pytest.mark.asyncio
async def test_expand_daily_slice_continuation_and_topic_timeline_budget() -> None:
    long_daily = _daily_detail("daily_long", date(2026, 8, 22), "试录焦虑", "A" * 160)
    full_daily_text = long_daily.document.render()

    timeline_page = TopicTimelinePage(
        document_id="topic_mic",
        title="外接麦克风",
        revision=1,
        day_blocks=(
            _topic_day_block(date(2026, 8, 20), "买麦克风之前" + "x" * 20),
            _topic_day_block(date(2026, 8, 22), "试录失败排查" + "y" * 20),
        ),
        next_offset=None,
        remaining_count=0,
        previous_segment=TopicSegmentPreview("选购阶段", "对比型号", date(2026, 8, 10), date(2026, 8, 18), 2),
    )

    executor = _build_executor(
        config=RecallConfig(page_token_budget=110, page_item_limit=15),
        read_daily_by_date=AsyncMock(return_value=long_daily),
        read_topic_timeline=AsyncMock(return_value=timeline_page),
    )

    # 1. expand(daily, date=...) 超长切片续读：两片拼接应完整还原全文。
    ctx = MemoryToolContext(character_id="char_1", snapshot_version=5, numbering=MemoryNumbering())
    slice1 = await executor.execute(
        ctx,
        tool_call_id="e1",
        tool_name="expand",
        raw_arguments=json.dumps({"kind": "daily", "date": "2026-08-22", "reason": "读当天日记"}, ensure_ascii=False),
    )
    assert slice1.result_page is not None and slice1.result_page.next_cursor == "c1"
    ctx_after_s1 = MemoryToolContext(
        character_id="char_1",
        snapshot_version=5,
        numbering=slice1.item_numbering,
        cursor_table=slice1.cursor_table,
    )
    slice2 = await executor.execute(
        ctx_after_s1,
        tool_call_id="e2",
        tool_name="expand",
        raw_arguments=json.dumps({
            "kind": "daily",
            "date": "2026-08-22",
            "cursor": slice1.result_page.next_cursor,
            "reason": "续读后文",
        }, ensure_ascii=False),
    )
    assert slice2.result_page is not None and slice2.result_page.next_cursor is None
    assert slice1.result_page.items[0].id == slice2.result_page.items[0].id
    assert slice1.result_page.items[0].content + slice2.result_page.items[0].content == full_daily_text

    # 2. expand(topic) 两块日块合计超 110 Token，应只返回第 1 块、把第 2 块留到 next_cursor 并保留相邻阶段导航。
    overview_id, numbering_with_topic = slice2.item_numbering.assign(
        kind=SelectionKind.TOPIC_OVERVIEW,
        document_id="topic_mic",
        revision=1,
        title="外接麦克风",
    )
    ctx_topic = MemoryToolContext(
        character_id="char_1",
        snapshot_version=5,
        numbering=numbering_with_topic,
        cursor_table=slice2.cursor_table,
    )
    topic_out = await executor.execute(
        ctx_topic,
        tool_call_id="e3",
        tool_name="expand",
        raw_arguments=json.dumps({"kind": "topic", "id": overview_id, "reason": "展开麦克风主题"}, ensure_ascii=False),
    )
    assert topic_out.result_page is not None
    assert len(topic_out.result_page.items) == 1
    assert topic_out.result_page.items[0].kind is SelectionKind.TOPIC_DAY
    assert topic_out.result_page.next_cursor == "c2"
    assert topic_out.result_page.remaining is not None and topic_out.result_page.remaining.remaining_count == 1
    assert topic_out.result_page.previous_segment is not None
    assert topic_out.result_page.previous_segment.segment_title == "选购阶段"


@pytest.mark.asyncio
async def test_expand_daily_by_date_without_diary_returns_correctable_error() -> None:
    """按日期展开日记时当天无日记（快照服务返回 None），应给模型可纠正的错误而不是抛出异常。"""
    executor = _build_executor(read_daily_by_date=AsyncMock(return_value=None))
    ctx = MemoryToolContext(character_id="char_1", snapshot_version=5, numbering=MemoryNumbering())

    outcome = await executor.execute(
        ctx,
        tool_call_id="e_missing",
        tool_name="expand",
        raw_arguments=json.dumps(
            {"kind": "daily", "date": "2026-08-01", "reason": "读当天日记"}, ensure_ascii=False,
        ),
    )

    assert outcome.tool_execution.status is ToolExecutionStatus.ERROR
    assert outcome.result_page is not None and not outcome.result_page.items
    assert "2026-08-01" in outcome.result_page.errors[0] and "list" in outcome.result_page.errors[0]
    # 失败的查阅不能分配编号。
    assert outcome.item_numbering.resolve(1) is None


@pytest.mark.asyncio
async def test_finish_selection_validation_and_next_turn_hint() -> None:
    executor = _build_executor(config=RecallConfig(finish_selection_max_items=2))
    numbering = MemoryNumbering()
    id1, numbering = numbering.assign(
        kind=SelectionKind.TOPIC_DAY, document_id="t1", revision=1, title="主题1", acquire_date=date(2026, 8, 25),
    )
    id2, numbering = numbering.assign(
        kind=SelectionKind.EVENT, document_id="e1", revision=1, title="事件1", acquire_date=date(2026, 8, 24),
    )
    id3, numbering = numbering.assign(
        kind=SelectionKind.DAILY, document_id="d1", revision=1, title="日记1", acquire_date=date(2026, 8, 24),
    )
    ctx = MemoryToolContext(character_id="char_1", snapshot_version=2, numbering=numbering)

    # 1. 编号不存在 + 不兼容类型（日记误填为事件） + 超过 finish_selection_max_items=2，一次性反馈 3 条错误。
    bad = await executor.execute(
        ctx,
        tool_call_id="f1",
        tool_name="finish_selection",
        raw_arguments=json.dumps({
            "reason_code": "selected",
            "selected": [
                {"kind": "event", "id": id3, "reason": "日记误写成事件"},
                {"kind": "daily", "id": 999, "reason": "编造的编号"},
                {"kind": "topic_day", "id": id1, "reason": "超额度"},
            ],
            "unresolved": [],
        }, ensure_ascii=False),
    )
    assert bad.tool_execution.status is ToolExecutionStatus.ERROR
    assert bad.receipt is not None and bad.receipt.accepted is False
    assert bad.final_selection is None
    assert len(bad.receipt.errors) == 3

    # 2. 修正后提交通过，产出带 next_turn_hint 的 MemoryFinalSelection。
    ok = await executor.execute(
        ctx,
        tool_call_id="f2",
        tool_name="finish_selection",
        raw_arguments=json.dumps({
            "reason_code": "selected",
            "selected": [
                {"kind": "topic_day", "id": id1, "reason": "记录了关键进展", "include_daily": False},
                {"kind": "event", "id": id2, "reason": "补充复测结果"},
            ],
            "unresolved": [],
            "next_turn_hint": "已核对主题1与事件1，若下轮追问更早阶段可直接从主题1向前展开。",
        }, ensure_ascii=False),
    )
    assert ok.tool_execution.status is ToolExecutionStatus.OK
    assert ok.receipt is not None and ok.receipt.accepted is True
    assert ok.final_selection is not None
    assert ok.final_selection.reason is RecallReason.SELECTED
    assert len(ok.final_selection.selected) == 2
    assert "主题1" in ok.final_selection.next_turn_hint


@pytest.mark.asyncio
async def test_semantic_search_filters_by_occurrence_date_and_falls_back_to_acquire() -> None:
    """语义检索指定 date_basis=occurrence 时应按发生日筛选，发生日全无命中时自动按获知日兜底。"""
    event_occ = EventCardMemoryDetail(
        document_id="ev_outage",
        character_id="char_1",
        title="公寓停电排查",
        acquire_date=date(2026, 11, 10),
        revision=1,
        updated_at=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc),
        document=EventCardMemoryContent(
            name="公寓停电排查",
            acquire_date=date(2026, 11, 10),
            entries=(EventCardEntryView(
                entry_id="e_outage",
                kind="event",
                actor="user",
                statement="11 月 6 日公寓突然停电了。",
                acquire_time=date(2026, 11, 10),
                occurrence_time=date(2026, 11, 6),
            ),),
        ),
    )
    hits = (
        SemanticMemoryHit(
            kind=SemanticMemoryKind.EVENT,
            document_id="ev_outage",
            revision=1,
            matched_entry_ids=("e_outage",),
            matched_dates=(),
            matched_segments=(),
            overview_matched=False,
        ),
    )
    material_reader = RecallMaterialReader(
        AsyncMock(return_value=event_occ),
        AsyncMock(),
        _CharCounter(),
    )
    executor = _build_executor(
        search_memories=AsyncMock(return_value=hits),
        material_reader=material_reader,
    )
    ctx = MemoryToolContext(character_id="char_1", snapshot_version=1, numbering=MemoryNumbering())

    # 1. 按发生日 2026-11-06 检索：虽然获知日是 11-10，但发生日命中 11-06，应直接返回且状态为 OK。
    matched = await executor.execute(
        ctx,
        tool_call_id="occ_1",
        tool_name="semantic_search",
        raw_arguments=json.dumps({
            "query": "公寓停电",
            "kinds": ["event"],
            "date_basis": "occurrence",
            "start_date": "2026-11-06",
            "end_date": "2026-11-06",
            "reason": "按发生日查找停电",
        }, ensure_ascii=False),
    )
    assert matched.tool_execution.status is ToolExecutionStatus.OK
    assert matched.result_page is not None and len(matched.result_page.items) == 1
    assert matched.result_page.items[0].title == "公寓停电排查"

    # 2. 按发生日 2026-11-10 检索：发生日无命中，但获知日是 11-10，应自动按获知日兜底并标记 FALLBACK。
    fallback = await executor.execute(
        ctx,
        tool_call_id="occ_2",
        tool_name="semantic_search",
        raw_arguments=json.dumps({
            "query": "公寓停电",
            "kinds": ["event"],
            "date_basis": "occurrence",
            "start_date": "2026-11-10",
            "end_date": "2026-11-10",
            "reason": "按发生日查 11-10",
        }, ensure_ascii=False),
    )
    assert fallback.tool_execution.status is ToolExecutionStatus.FALLBACK
    assert fallback.result_page is not None and len(fallback.result_page.items) == 1
    assert fallback.result_page.hint is not None and "获知日" in fallback.result_page.hint


@pytest.mark.asyncio
async def test_keyword_search_semantic_fallback_cursor_paginates_via_keyword_search() -> None:
    """keyword_search 转语义兜底后签发的短游标，应允许模型继续调用 keyword_search 无缝翻页。"""
    events = {
        f"ev_{i}": _event_detail(f"ev_{i}", date(2026, 8, 20 + i), f"相关经历{i}", f"内容{i}")
        for i in range(1, 5)
    }
    hits = tuple(
        SemanticMemoryHit(
            kind=SemanticMemoryKind.EVENT,
            document_id=f"ev_{i}",
            revision=1,
            matched_entry_ids=(f"e_{i}",),
            matched_dates=(),
            matched_segments=(),
            overview_matched=False,
        )
        for i in range(1, 5)
    )
    material_reader = RecallMaterialReader(
        AsyncMock(side_effect=lambda _c, _v, doc_id: events[doc_id]),
        AsyncMock(),
        _CharCounter(),
    )
    executor = _build_executor(
        config=RecallConfig(page_item_limit=2, semantic_page_distinct_memory_docs=2),
        search_memories=AsyncMock(return_value=hits),
        material_reader=material_reader,
        search_event_cards=AsyncMock(return_value=EventCardMemorySearchPage(items=(), next_cursor=None)),
        enable_keyword_semantic_fallback=True,
    )
    ctx = MemoryToolContext(character_id="char_1", snapshot_version=2, numbering=MemoryNumbering())

    # 1. 第 1 页：字面词无命中，自动兜底语义检索，返回前 2 条并签发短游标 c1。
    page1 = await executor.execute(
        ctx,
        tool_call_id="kw_fb_1",
        tool_name="keyword_search",
        raw_arguments=json.dumps({
            "literal_terms": ["不存在的字面词"],
            "kinds": ["event"],
            "reason": "查不到时兜底语义",
        }, ensure_ascii=False),
    )
    assert page1.tool_execution.status is ToolExecutionStatus.FALLBACK
    assert page1.result_page is not None and len(page1.result_page.items) == 2
    assert page1.result_page.next_cursor == "c1"

    # 2. 第 2 页：模型按习惯继续调用 keyword_search + cursor="c1"，必须顺利翻出剩余 2 条。
    ctx2 = MemoryToolContext(
        character_id="char_1",
        snapshot_version=2,
        numbering=page1.item_numbering,
        cursor_table=page1.cursor_table,
    )
    page2 = await executor.execute(
        ctx2,
        tool_call_id="kw_fb_2",
        tool_name="keyword_search",
        raw_arguments=json.dumps({
            "literal_terms": ["不存在的字面词"],
            "kinds": ["event"],
            "cursor": "c1",
            "reason": "继续翻下一页",
        }, ensure_ascii=False),
    )
    assert page2.tool_execution.status is ToolExecutionStatus.FALLBACK
    assert page2.result_page is not None and not page2.result_page.errors
    assert len(page2.result_page.items) == 2
    assert page2.result_page.next_cursor is None
    assert {item.title for item in page1.result_page.items}.isdisjoint({item.title for item in page2.result_page.items})
