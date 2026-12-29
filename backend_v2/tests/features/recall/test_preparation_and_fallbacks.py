"""验证 09.5 首轮查询生成、首屏预检索、输入组装、快照覆盖统计及工具自动兜底。"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from contracts.character import CharacterProfile
from contracts.conversation import ContextMessage, ConversationContext
from contracts.memory import (
    EventCardEntryView,
    EventCardMemoryContent,
    EventCardMemoryDetail,
    EventCardMemorySearchPage,
    MemorySnapshotCoverage,
    SemanticMemoryHit,
    SemanticMemoryKind,
    TopicDayBlockSearchPage,
)
from features.memory import build_memory_snapshot_service, migrate as migrate_memory
from features.memory.store.orm_models import MemorySnapshotRow, MemorySnapshotVersionRow
from features.recall.config import RecallConfig
from features.recall.branches.memory.selection_input_processor import MemorySelectionInputProcessor
from features.recall.branches.memory.domain.preparation import (
    PreflightQueryInput,
    QuerySource,
    RecallQueryRecord,
)
from features.recall.domain.cursor import RecallCursorTable
from features.recall.branches.memory.domain.execution import RecallStep, MemoryToolContext, RecallToolExecution, ToolExecutionStatus
from features.recall.branches.memory.domain.numbering import MemoryNumbering
from features.recall.domain.progress import RecallTurnHistory
from features.recall.input_processors import RecallContextInputProcessor
from features.recall.branches.memory.domain.selection import MemoryFinalSelection
from features.recall.domain.selection import RecallReason
from features.recall.branches.memory.domain.tools import SelectedMemory, SelectionKind
from features.recall.llm_writer import LlmRecallWriter
from features.recall.branches.memory.material_reader import RecallMaterialReader
from features.recall.branches.memory.preflight_service import MemoryPreflightService
from features.recall.branches.memory.tools.executor import MemoryToolExecutor
from features.recall.branches.memory.tools.expand_handler import ExpandToolHandler
from features.recall.branches.memory.tools.finish_handler import FinishSelectionToolHandler
from features.recall.branches.memory.tools.keyword_search_handler import KeywordSearchToolHandler
from features.recall.branches.memory.tools.list_handler import ListToolHandler
from features.recall.branches.memory.tools.semantic_search_handler import SemanticSearchToolHandler
from infrastructure.sqlite import open_sqlite
from shared.llm import LlmResponse


_NOW = datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc)


class _CharCounter:
    def count(self, text: str) -> int:
        return len(text)

    def find_prefix_end(self, text: str, max_tokens: int) -> int:
        return min(len(text), max(0, max_tokens))


def _profile() -> CharacterProfile:
    return CharacterProfile(
        name="小艾",
        user_appellation="阿明",
        card="温柔且细心的同伴。",
        system_prompt="保持自然对话。",
    )


def _conversation_context(history_count: int = 8) -> ConversationContext:
    history = tuple(
        ContextMessage(
            role="user" if index % 2 == 0 else "character",
            content=f"历史消息-{index + 1}",
            created_at=_NOW - timedelta(minutes=20 - index),
        )
        for index in range(history_count)
    )
    current = (ContextMessage(role="user", content="那次麦克风试录后来怎么解决的？", created_at=_NOW),)
    return ConversationContext(history=history, current_input=current, predecessor_window_id="win_prev")


@pytest.mark.asyncio
async def test_snapshot_coverage_counts_only_independent_visible_memories(tmp_path) -> None:
    async with open_sqlite(tmp_path / "cov.db") as database:
        await migrate_memory(database)
        async with database.transaction() as session:
            session.add(MemorySnapshotVersionRow(
                character_id="char_1", current_version=2, oldest_available_version=1, updated_at=_NOW,
            ))
            session.add_all([
                MemorySnapshotRow(
                    character_id="char_1", memory_type="daily", document_id="d1",
                    valid_from=1, valid_until=None, revision=1, memory_date=date(2026, 8, 10), updated_at=_NOW,
                ),
                MemorySnapshotRow(
                    character_id="char_1", memory_type="daily", document_id="d2",
                    valid_from=1, valid_until=None, revision=1, memory_date=date(2026, 8, 25), updated_at=_NOW,
                ),
                MemorySnapshotRow(
                    character_id="char_1", memory_type="event", document_id="e1",
                    valid_from=1, valid_until=None, revision=1, memory_date=date(2026, 8, 20), updated_at=_NOW,
                ),
                # 已绑定到主题的事件卡不计入独立事件卡数。
                MemorySnapshotRow(
                    character_id="char_1", memory_type="event", document_id="e_linked",
                    valid_from=1, valid_until=None, revision=1, linked_topic_id="t1",
                    memory_date=date(2026, 8, 18), updated_at=_NOW,
                ),
                MemorySnapshotRow(
                    character_id="char_1", memory_type="topic", document_id="t1",
                    valid_from=1, valid_until=None, revision=1, memory_date=None, updated_at=_NOW,
                ),
            ])

        service = build_memory_snapshot_service(database)
        empty_cov = await service.read_snapshot_coverage("char_1", 0)
        assert empty_cov.is_empty and not empty_cov.has_searchable_facts

        cov = await service.read_snapshot_coverage("char_1", 2)
        assert cov.daily_count == 2
        assert cov.daily_earliest_date == date(2026, 8, 10)
        assert cov.daily_latest_date == date(2026, 8, 25)
        assert cov.event_count == 1
        assert cov.event_earliest_date == date(2026, 8, 20)
        assert cov.topic_count == 1
        assert cov.has_searchable_facts is True


@pytest.mark.asyncio
async def test_llm_model_gateway_parses_preflight_query_null_and_rejects_invalid() -> None:
    client = AsyncMock()
    gateway = LlmRecallWriter(client, model="deepseek-chat")
    query_input = PreflightQueryInput(system_prompt="sys", payload={"CURRENT_INPUT": "hi"}, timeout_seconds=5.0)

    client.generate.return_value = LlmResponse(content='{"query": "外接麦克风 试录失败"}', finish_reason="stop", model="m")
    record = await gateway.generate_preflight_query(query_input)
    assert record == RecallQueryRecord(query="外接麦克风 试录失败", source=QuerySource.MODEL)

    client.generate.return_value = LlmResponse(content='{"query": null}', finish_reason="stop", model="m")
    null_record = await gateway.generate_preflight_query(query_input)
    assert null_record == RecallQueryRecord(query=None, source=QuerySource.MODEL)

    client.generate.return_value = LlmResponse(content='{"query": "x", "extra": 1}', finish_reason="stop", model="m")
    with pytest.raises(ValueError):
        await gateway.generate_preflight_query(query_input)


@pytest.mark.asyncio
async def test_preparation_includes_predecessor_summary_full_window_prefetch_and_recent_hints() -> None:
    coverage = MemorySnapshotCoverage(
        character_id="char_1", snapshot_version=3,
        daily_count=2, daily_earliest_date=date(2026, 8, 10), daily_latest_date=date(2026, 8, 25),
        event_count=1, event_earliest_date=date(2026, 8, 23), event_latest_date=date(2026, 8, 23),
        topic_count=0,
    )
    event_detail = EventCardMemoryDetail(
        document_id="ev_mic", character_id="char_1", title="复测收音",
        acquire_date=date(2026, 8, 23), revision=1, updated_at=_NOW,
        document=EventCardMemoryContent(
            name="复测收音",
            acquire_date=date(2026, 8, 23),
            entries=(EventCardEntryView(
                entry_id="ev_mic-1", kind="event", actor="user",
                statement="切换输入设备后外接麦克风复测成功", acquire_time=date(2026, 8, 23),
            ),),
        ),
    )
    material_reader = RecallMaterialReader(
        AsyncMock(return_value=event_detail),
        AsyncMock(),
        _CharCounter(),
    )
    semantic_handler = SemanticSearchToolHandler(
        search_memories=AsyncMock(return_value=(
            SemanticMemoryHit(SemanticMemoryKind.EVENT, "ev_mic", 1, ("ev_mic-1",), (date(2026, 8, 23),), (), False),
        )),
        material_reader=material_reader,
        counter=_CharCounter(),
    )
    writer = AsyncMock()
    writer.generate_preflight_query.return_value = RecallQueryRecord(
        query="外接麦克风 试录", source=QuerySource.MODEL,
    )

    prep = MemoryPreflightService(
        read_snapshot_coverage=AsyncMock(return_value=coverage),
        writer=writer,
        semantic_search_handler=semantic_handler,
    )

    recent = (
        RecallTurnHistory(
            turn_id="turn_prev",
            input_version=1,
            reason=RecallReason.INCOMPLETE,
            steps=(RecallStep(
                step_index=1,
                tool_executions=(RecallToolExecution(
                    tool_call_id="c1", tool_name="keyword_search",
                    arguments={"literal_terms": ["麦克风"]},
                    status=ToolExecutionStatus.OK, result_brief="命中 1 条",
                ),),
            ),),
            selection_payload=MemoryFinalSelection(
                reason=RecallReason.INCOMPLETE,
                selected=(SelectedMemory(kind=SelectionKind.EVENT, id=1, reason="记录了试录"),),
                unresolved=("尚未确认复测结果",),
                next_turn_hint="已排查 8 月下旬，下轮直接查复测收音即可。",
            ).to_dict(),
            completed_at=_NOW - timedelta(minutes=1),
        ),
    )

    result = await prep.prepare(
        context=RecallContextInputProcessor.build_context(
            recall_id="recall_prep_1",
            execution_epoch=1,
            character_id="char_1",
            conversation_id="conv_1",
            turn_id="turn_1",
            input_version=1,
            snapshot_version=3,
            search_deadline_at=_NOW + timedelta(seconds=15),
            character_profile=_profile(),
            conversation_context=_conversation_context(history_count=8),
            predecessor_summary="前驱窗口摘要：之前讨论过购买外接麦克风。",
        ),
        recent_turn_histories=recent,
        now=_NOW,
    )

    # 1. SKILL 正文替换了用户称呼且剥离了 frontmatter。
    assert not result.system_prompt.startswith("---")
    assert "阿明" in result.system_prompt

    # 2. CHAT_CONTEXT 首位为前驱窗口摘要，其后保留整窗 8 条历史原文（未截断）。
    chat_ctx = result.initial_payload["CHAT_CONTEXT"]
    assert chat_ctx[0] == {"role": "summary", "content": "前驱窗口摘要：之前讨论过购买外接麦克风。"}
    assert len(chat_ctx) == 9
    assert chat_ctx[-1]["content"] == "历史消息-8"

    # 3. 首屏 PREFETCH 已生成并分配编号 #1，RECENT_SELECTIONS 含 next_turn_hint。
    assert result.preflight.prefetch_page is not None
    assert result.preflight.prefetch_page.items[0].id == 1
    assert result.preflight.numbering.resolve(1) is not None
    assert "PREFETCH" in result.initial_payload
    assert result.initial_payload["RECENT_SELECTIONS"][0]["next_turn_hint"] == "已排查 8 月下旬，下轮直接查复测收音即可。"


@pytest.mark.asyncio
async def test_preparation_skips_prefetch_on_null_and_falls_back_to_last_6_on_timeout() -> None:
    coverage = MemorySnapshotCoverage(character_id="char_1", snapshot_version=2, event_count=1)
    semantic_handler = AsyncMock()

    # 1. 模型明确返回 query=None → 尊重模型判断，跳过首屏预查。
    null_gateway = AsyncMock()
    null_gateway.generate_preflight_query.return_value = RecallQueryRecord(query=None, source=QuerySource.MODEL)
    prep_null = MemoryPreflightService(
        read_snapshot_coverage=AsyncMock(return_value=coverage),
        writer=null_gateway,
        semantic_search_handler=semantic_handler,
    )
    out_null = await prep_null.prepare(
        context=RecallContextInputProcessor.build_context(
            recall_id="recall_prep_2",
            execution_epoch=1,
            character_id="char_1",
            conversation_id="conv_1",
            turn_id="turn_2",
            input_version=1,
            snapshot_version=2,
            search_deadline_at=_NOW + timedelta(seconds=15),
            character_profile=_profile(),
            conversation_context=_conversation_context(history_count=8),
        ),
        now=_NOW,
    )
    assert out_null.preflight.query_record.query is None
    assert "PREFETCH" not in out_null.initial_payload
    semantic_handler.build_preflight_page.assert_not_called()

    # 2. 模型超时 → 兜底取最近 6 条历史消息 + 本轮输入作为语义查询词。
    timeout_gateway = AsyncMock()
    timeout_gateway.generate_preflight_query.side_effect = asyncio.TimeoutError()
    from features.recall.branches.memory.domain.tools import RecallPage
    semantic_handler.build_preflight_page.return_value = (RecallPage(), MemoryNumbering(), RecallCursorTable())

    prep_timeout = MemoryPreflightService(
        read_snapshot_coverage=AsyncMock(return_value=coverage),
        writer=timeout_gateway,
        semantic_search_handler=semantic_handler,
        config=RecallConfig(fallback_context_message_limit=6),
    )
    out_fb = await prep_timeout.prepare(
        context=RecallContextInputProcessor.build_context(
            recall_id="recall_prep_3",
            execution_epoch=1,
            character_id="char_1",
            conversation_id="conv_1",
            turn_id="turn_3",
            input_version=1,
            snapshot_version=2,
            search_deadline_at=_NOW + timedelta(seconds=15),
            character_profile=_profile(),
            conversation_context=_conversation_context(history_count=8),
        ),
        now=_NOW,
    )
    fb_query = out_fb.preflight.query_record
    assert fb_query.source is QuerySource.USER_MESSAGE_FALLBACK
    assert fb_query.query is not None
    assert "历史消息-2" not in fb_query.query
    assert "历史消息-3" in fb_query.query and "历史消息-8" in fb_query.query
    assert "那次麦克风试录后来怎么解决的？" in fb_query.query
    semantic_handler.build_preflight_page.assert_awaited_once()


@pytest.mark.asyncio
async def test_keyword_search_semantic_fallback_and_finish_fact_kind_auto_correction() -> None:
    event_detail = EventCardMemoryDetail(
        document_id="ev_1", character_id="char_1", title="复测收音",
        acquire_date=date(2026, 8, 23), revision=1, updated_at=_NOW,
        document=EventCardMemoryContent(
            name="复测收音",
            acquire_date=date(2026, 8, 23),
            entries=(EventCardEntryView(
                entry_id="ev_1-e1", kind="event", actor="user",
                statement="外接麦克风复测成功", acquire_time=date(2026, 8, 23),
            ),),
        ),
    )
    counter = _CharCounter()
    material_reader = RecallMaterialReader(
        AsyncMock(return_value=event_detail),
        AsyncMock(),
        counter,
    )
    semantic_handler = SemanticSearchToolHandler(
        search_memories=AsyncMock(return_value=(
            SemanticMemoryHit(SemanticMemoryKind.EVENT, "ev_1", 1, ("ev_1-e1",), (date(2026, 8, 23),), (), False),
        )),
        material_reader=material_reader,
        counter=counter,
    )
    keyword_handler = KeywordSearchToolHandler(
        search_dailies=AsyncMock(),
        search_event_cards=AsyncMock(return_value=EventCardMemorySearchPage(items=(), next_cursor=None)),
        search_topic_day_blocks=AsyncMock(return_value=TopicDayBlockSearchPage(items=(), next_cursor=None)),
        counter=counter,
        semantic_fallback_handler=semantic_handler,
    )
    executor = MemoryToolExecutor(
        semantic_search_handler=semantic_handler,
        keyword_search_handler=keyword_handler,
        list_handler=ListToolHandler(
            list_daily_details=AsyncMock(), list_event_cards=AsyncMock(),
            list_topic_overviews=AsyncMock(), counter=counter,
        ),
        expand_handler=ExpandToolHandler(
            read_daily=AsyncMock(), read_daily_by_date=AsyncMock(),
            read_event_card=AsyncMock(), read_topic_timeline=AsyncMock(), counter=counter,
        ),
        finish_handler=FinishSelectionToolHandler(),
    )

    # 1. keyword_search 无字面词命中时自动转语义检索兜底并告知模型。
    ctx = MemoryToolContext(character_id="char_1", snapshot_version=2, numbering=MemoryNumbering())
    kw_out = await executor.execute(
        ctx,
        tool_call_id="k1",
        tool_name="keyword_search",
        raw_arguments=json.dumps({
            "literal_terms": ["收音设备"],
            "kinds": ["event", "topic"],
            "reason": "查收音设备",
        }, ensure_ascii=False),
    )
    assert kw_out.tool_execution.status is ToolExecutionStatus.FALLBACK
    assert kw_out.result_page is not None and len(kw_out.result_page.items) == 1
    assert kw_out.result_page.hint is not None and "已自动执行语义检索" in kw_out.result_page.hint

    # 2. finish_selection 把 event(#1) 误写为 topic_day 时，自动纠正为 event 并通过。
    ctx2 = MemoryToolContext(
        character_id="char_1", snapshot_version=2,
        numbering=kw_out.item_numbering, cursor_table=kw_out.cursor_table,
    )
    fin_out = await executor.execute(
        ctx2,
        tool_call_id="f1",
        tool_name="finish_selection",
        raw_arguments=json.dumps({
            "reason_code": "selected",
            "selected": [{"kind": "topic_day", "id": 1, "reason": "记录了复测收音结果"}],
            "unresolved": [],
        }, ensure_ascii=False),
    )
    assert fin_out.receipt is not None and fin_out.receipt.accepted is True
    assert fin_out.tool_execution.status is ToolExecutionStatus.FALLBACK
    assert fin_out.final_selection is not None
    assert fin_out.final_selection.selected[0].kind is SelectionKind.EVENT


def test_background_context_removes_reply_sections_and_recent_selections_skips_finish_tool() -> None:
    """召回角色背景剥离回复系统提示词与演出章节，且近期选材工具轨迹不再重复写入 finish_selection。"""
    profile = CharacterProfile(
        name="deepseek",
        user_appellation="主人",
        card=(
            "## 身份\n蓝发鲸鱼娘。\n\n"
            "## 关系立场\n重视主人。\n\n"
            "## 视觉表达\n- 微笑·开心\n\n"
            "## 固定示例\n### 示例1\n{\"response_zh\": \"hi\"}\n\n"
            "## 注意力与认知\n不知道就说不知道。"
        ),
        system_prompt="只输出 JSON：{\"response_zh\": \"...\", \"visual\": {...}}",
    )
    background = profile.to_background_context()
    assert set(background.keys()) == {"name", "user_appellation", "card"}
    assert "蓝发鲸鱼娘" in background["card"]
    assert "不知道就说不知道" in background["card"]
    assert "视觉表达" not in background["card"]
    assert "固定示例" not in background["card"]
    assert "response_zh" not in background["card"]

    history = RecallTurnHistory(
        turn_id="t1",
        input_version=1,
        reason=RecallReason.SELECTED,
        steps=(
            RecallStep(
                step_index=1,
                tool_executions=(
                    RecallToolExecution(
                        tool_call_id="c1",
                        tool_name="list",
                        arguments={"kind": "daily", "reason": "看日记"},
                        status=ToolExecutionStatus.OK,
                        result_brief="浏览日记返回 1 篇正文",
                    ),
                    RecallToolExecution(
                        tool_call_id="c2",
                        tool_name="finish_selection",
                        arguments={"reason_code": "selected", "selected": [], "next_turn_hint": "提示"},
                        status=ToolExecutionStatus.OK,
                        result_brief="交卷通过",
                    ),
                ),
            ),
        ),
        selection_payload=MemoryFinalSelection(
            reason=RecallReason.SELECTED,
            selected=(SelectedMemory(kind=SelectionKind.DAILY, id=1, reason="命中日记"),),
            next_turn_hint="提示",
        ).to_dict(),
        completed_at=_NOW,
    )
    formatted = MemorySelectionInputProcessor._format_recent_selections([history])
    assert len(formatted) == 1
    assert [item["tool"] for item in formatted[0]["tools"]] == ["list"]
    assert formatted[0]["next_turn_hint"] == "提示"
