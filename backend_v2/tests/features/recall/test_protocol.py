"""用固定材料走查召回协议，不调用模型或数据库。"""

import json
import re
from datetime import date
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from contracts.memory import TopicSegmentPreview, TopicTimelinePage
from contracts.recall import RecallRequest, RecallResult, RecallStatus
from features.recall.branches.memory.domain.tools import (
    MemoryKind,
    MemoryPreview,
    RecallItem,
    RecallPage,
    MemoryRecallTool,
    RemainingMaterials,
    SelectionKind,
)
from features.recall.domain.selection import SelectionReason, SelectionReceipt
from features.recall.branches.memory.tools.definitions import MemoryToolDefinitions
from features.recall.branches.memory.topic_page_builder import TopicPageBuilder

SKILL = Path(__file__).parents[3] / "features/recall/branches/memory/prompts/memory-selection/SKILL.md"


def test_segment_navigation_survives_last_page_without_exposing_internal_ids():
    """本阶段读完仍能看到下一阶段的线索，预览没有可提交编号。"""
    page = TopicTimelinePage(
        document_id="internal-topic", title="毕业论文", revision=3, day_blocks=(),
        remaining_count=0, next_offset=None,
        next_segment=TopicSegmentPreview("仿真", "验证算法", date(2026, 3, 3), date(2026, 3, 8), 4),
    )
    result = TopicPageBuilder.build(page, items=(), next_cursor=None)
    payload = TypeAdapter(RecallPage).dump_python(result, mode="json", exclude_none=True)
    assert "remaining" not in payload and "next_cursor" not in payload
    assert payload["next_segment"] == {
        "kind": "topic", "title": "毕业论文", "segment_title": "仿真",
        "segment_description": "验证算法", "start_date": "2026-03-03",
        "end_date": "2026-03-08", "block_count": 4,
    }


def parse(name, **arguments):
    return MemoryToolDefinitions.parse_arguments(name, json.dumps(arguments, ensure_ascii=False))


def finish(reason_code, selected=(), unresolved=()):
    return parse("finish_selection", reason_code=reason_code, selected=selected, unresolved=unresolved)


def test_reply_boundary_and_empty_selection():
    request = RecallRequest("conversation", "turn", 2, "job", 1)
    assert request.input_version == 2
    assert finish("no_memory_needed").selected == ()
    assert finish("no_relevant_memory").selected == ()
    assert RecallResult("run", RecallStatus.EMPTY).summary == ""
    assert RecallResult("run", RecallStatus.READY, "上次约好周末见。").summary
    with pytest.raises(ValueError):
        RecallResult("run", RecallStatus.INCOMPLETE, "未核验材料")
    with pytest.raises(ValueError):
        RecallResult("run", RecallStatus.READY)


def test_daily_can_be_read_and_selected_without_events():
    search = parse("keyword_search", kinds=["daily"], literal_terms=["称呼"], reason="查找称呼偏好")
    assert search.literal_terms == ("称呼",)
    page = parse("list", kind="daily", start_date="2026-03-01", reason="按日浏览")
    assert page.kind == MemoryKind.DAILY
    daily = parse("expand", kind="daily", date="2026-03-15", reason="读当天的日记")
    assert daily.date == date(2026, 3, 15)
    result = RecallPage(items=(RecallItem(
        id=3, kind=SelectionKind.DAILY, title="称呼", content="今天说起了称呼。", date=daily.date,
    ),))
    item = TypeAdapter(RecallPage).dump_python(result, mode="json")["items"][0]
    assert set(item) == {"id", "kind", "title", "content", "date", "segment_index"}
    selection = finish("selected", [{"id": item["id"], "kind": item["kind"], "reason": "核对称呼"}])
    assert selection.selected[0].kind == SelectionKind.DAILY


def test_topic_navigation_and_mixed_selection():
    search = parse("semantic_search", query="面试时的调参问题", reason="定位面试经历")
    assert search.kinds == (MemoryKind.EVENT, MemoryKind.TOPIC)
    overview = RecallItem(id=1, kind=SelectionKind.TOPIC_OVERVIEW, title="面试", content="准备阶段")
    assert parse("expand", kind="topic", id=overview.id, reason="读早期进展").id == 1
    result = RecallPage(items=(RecallItem(
        id=2, kind=SelectionKind.TOPIC_DAY, title="面试", content="模拟面试", segment_index=1,
    ),), next_cursor="page2")
    assert parse("expand", kind="topic", id=1, cursor=result.next_cursor, reason="继续阅读").cursor == "page2"
    assert parse("expand", kind="topic", id=2, direction="before", reason="查看前因").direction == "before"
    selection = finish("selected", [
        {"id": 2, "kind": "topic_day", "reason": "核对模拟面试", "include_daily": False},
        {"id": 4, "kind": "event", "reason": "补充后来发生的事"},
    ])
    assert selection.selected[0].include_daily is False
    assert selection.selected[1].include_daily is None
    assert SelectionReceipt(accepted=True).errors == ()
    assert not SelectionReceipt(accepted=False, errors=("编号未展示",)).accepted


@pytest.mark.parametrize(("name", "arguments"), [
    ("trace", {}),
    ("semantic_search", {"kinds": ["daily"], "query": "面试"}),
    ("semantic_search", {"query": "   "}),
    ("semantic_search", {"kinds": ["topic", "topic"], "query": "面试"}),
    ("keyword_search", {"literal_terms": [" "]}),
    ("keyword_search", {"kinds": ["daily"], "literal_terms": ["称呼"], "date_basis": "occurrence"}),
    ("list", {"kind": "daily", "date_basis": "occurrence"}),
    ("list", {"kind": "topic", "start_date": "2026-03-02", "end_date": "2026-03-01"}),
    ("list", {"kind": "daily", "cursor": " "}),
    ("expand", {"kind": "event", "date": "2026-03-01"}),
    ("expand", {"kind": "event", "id": 1, "direction": "after"}),
    ("expand", {"kind": "daily", "date": "2026-02-30"}),
    ("expand", {"kind": "daily", "id": 1, "date": "2026-03-01"}),
    ("expand", {"kind": "topic", "id": True}),
    ("expand", {"kind": "topic", "id": "1"}),
    ("expand", {"kind": "topic", "id": 1, "character_id": "other"}),
])
def test_invalid_tool_arguments(name, arguments):
    with pytest.raises(ValueError):
        parse(name, reason="查询", **arguments)


def test_finish_rejects_conflicts_and_unknown_fields():
    item = {"kind": "daily", "id": 1, "reason": "核对约定"}
    with pytest.raises(ValueError):
        finish("selected")
    with pytest.raises(ValueError):
        finish("no_memory_needed", [item])
    with pytest.raises(ValueError):
        finish("incomplete")
    assert finish("incomplete", [item], ["缺少后续日期"]).unresolved
    for invalid in ([item, item], [dict(item, include_daily=True)], [dict(item, card_id="real")]):
        with pytest.raises(ValueError):
            finish("selected", invalid)


def test_skill_and_tool_declarations_agree():
    skill = SKILL.read_text(encoding="utf-8")
    tools = MemoryToolDefinitions.build()
    assert [tool["function"]["name"] for tool in tools] == list(MemoryRecallTool)
    for value in (*MemoryRecallTool, *SelectionKind, *SelectionReason):
        assert value.value in skill
    for tool in tools:
        assert tool["function"]["parameters"]["additionalProperties"] is False
    assert MemoryToolDefinitions.build(submission_only=True) == [tools[-1]]
    assert "用角色第一人称" in skill
    assert "不要在交接笔记里改写缺口" in skill
    assert "unresolved 用角色第一人称" in tools[-1]["function"]["description"]


def test_skill_preserves_metadata_and_uses_current_tool_arguments():
    skill = SKILL.read_text(encoding="utf-8")
    assert skill.startswith(f"---\nname: {SKILL.parent.name}\ndescription: ")
    assert "\nmetadata:\n  version:" in skill and "\n---\n" in skill
    assert "{{ user_name }}" in skill
    examples = re.findall(r"```json\n(.*?)\n```", skill, re.DOTALL)
    calls = [json.loads(example) for example in examples]
    assert {call["tool"] for call in calls} == set(MemoryRecallTool)
    for call in calls:
        parse(call["tool"], **call["arguments"])


def test_remaining_preview_only_exposes_navigation():
    preview = MemoryPreview(
        kind=MemoryKind.TOPIC, title="面试", start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 8), segment_title="模拟面试", block_count=4,
    )
    page = RecallPage(next_cursor="page2", remaining=RemainingMaterials(remaining_count=8, previews=(preview,)))
    payload = TypeAdapter(RecallPage).dump_python(page, mode="json", exclude_none=True)
    assert payload["remaining"]["previews"] == [{
        "kind": "topic", "title": "面试", "start_date": "2026-03-01",
        "end_date": "2026-03-08", "segment_title": "模拟面试", "block_count": 4,
    }]
    assert "hint" not in payload
    assert RemainingMaterials(remaining_count=8).previews == ()
    assert RecallPage().remaining is None
    with pytest.raises(ValueError):
        RemainingMaterials(remaining_count=8, previews=(preview,) * 4)
    with pytest.raises(ValueError):
        RemainingMaterials(remaining_count=1, previews=(preview,) * 2)
    with pytest.raises(ValueError):
        RemainingMaterials(remaining_count=0)
