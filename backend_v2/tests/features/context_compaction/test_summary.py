"""摘要结构的解析、校验与渲染。"""

import json

import pytest

from features.context_compaction.domain.summary import SummaryDocument, SummaryOutputError

REF = {"turn_id": "turn-1", "revision": 2, "window_id": "window-1"}


def payload(**overrides):
    """造一份合法的模型输出。

    Args:
        overrides: 要覆盖的字段。

    Returns:
        摘要字典。
    """

    data = {
        "summary": "主人这两天在准备搬家，先出清旧物。",
        "source_refs": [REF],
        "keywords": ["搬家", "旧物"],
    }
    data.update(overrides)
    return data


def test_a_minimal_summary_round_trips():
    document = SummaryDocument.from_json(payload())

    rendered = json.loads(document.render())
    assert rendered == {"历史": "主人这两天在准备搬家，先出清旧物。", "聊天关键词": ["搬家", "旧物"]}


def test_active_commitments_are_rendered_and_others_are_dropped():
    document = SummaryDocument.from_json(payload(commitments=[
        {
            "commitment_id": "c1",
            "role": "both",
            "text": "先出清旧物再搬家",
            "revision": 1,
            "status": "active",
            "source_refs": [REF],
            "decided_on": "2026-09-12",
            "planned_for": "2026-09-13",
        },
        {
            "commitment_id": "c2",
            "role": "user",
            "text": "不再熬夜",
            "revision": 1,
            "status": "cancelled",
            "source_refs": [REF],
            "decided_on": "2026-09-01",
            "planned_for": None,
        },
    ]))

    rendered = json.loads(document.render())
    assert rendered["有效约定"] == [
        {"主体": "both", "内容": "先出清旧物再搬家", "决定日期": "2026-09-12", "执行日期": "2026-09-13"},
    ]


def test_the_rendered_text_has_no_audit_fields():
    rendered = SummaryDocument.from_json(payload(
        latest_topic={"text": "在开玩笑", "source_refs": [REF]},
    )).render()

    assert "source_refs" not in rendered
    assert "revision" not in rendered
    assert json.loads(rendered)["最新话题"] == "在开玩笑"


def test_a_scene_state_is_rendered_when_present():
    rendered = json.loads(SummaryDocument.from_json(payload(
        scene_state={
            "location": "新家",
            "story_time": None,
            "participants": ["主人"],
            "ongoing_actions": ["整理箱子"],
            "relationship_context": [],
            "character_known_information": [],
            "character_unknown_information": [],
            "source_refs": [REF],
        },
    )).render())

    assert rendered["剧情状态"]["地点"] == "新家"
    assert rendered["剧情状态"]["进行中动作"] == ["整理箱子"]


@pytest.mark.parametrize(("data", "message"), [
    ({**payload(), "extra": 1}, "协议外字段"),
    ({**payload(), "summary": "  "}, "缺少正文"),
    ({**payload(), "source_refs": []}, "缺少来源引用"),
    ({**payload(), "keywords": []}, "话题关键词"),
    ({**payload(), "keywords": ["搬家", "搬家"]}, "关键词不能重复"),
    ({**payload(), "source_refs": [{"turn_id": "t", "window_id": "s"}]}, "来源引用"),
    ({**payload(), "latest_topic": {"text": "x", "source_refs": [REF], "extra": 1}}, "最新话题"),
    ({**payload(), "tone_context": [{
        "emotion": "烦躁", "temporal_context": None, "current_status": "未知",
        "source_refs": [REF],
    }]}, "JSON null"),
])
def test_bad_output_is_rejected(data, message):
    with pytest.raises(SummaryOutputError, match=message):
        SummaryDocument.from_json(data)


def test_a_commitment_without_a_date_is_rejected():
    with pytest.raises(SummaryOutputError, match="决定日期"):
        SummaryDocument.from_json(payload(commitments=[{
            "commitment_id": "c1",
            "role": "user",
            "text": "先出清旧物",
            "revision": 1,
            "status": "active",
            "source_refs": [REF],
            "decided_on": None,
            "planned_for": None,
        }]))


def test_the_content_hash_follows_the_rendered_text():
    first = SummaryDocument.from_json(payload())
    second = SummaryDocument.from_json(payload(summary="主人这两天在搬家。"))

    assert first.content_hash() != second.content_hash()
    assert first.content_hash() == SummaryDocument.from_json(payload()).content_hash()