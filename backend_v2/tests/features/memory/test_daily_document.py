"""验证日记正文的解析、渲染、指纹与存量读取。"""

from datetime import date

import pytest

from features.memory.domain.daily.document import (
    DailyDocument, DailyOutputError, IntentionCertainty, IntentionOwner, IntentionStatus,
    MomentKind, ProfileFactKind,
)
from shared.errors import StoredPayloadError


def payload(**sections) -> dict:
    """造一份完整的模型输出，可以按栏目替换。"""
    body = {
        "title": "雨停的那天",
        "memorable_moments": [
            {"kind": "milestone", "text": "第一次一起去看海。", "source_turn_ids": ["t1"]},
        ],
        "profile_facts": [
            {
                "kind": "preference",
                "text": "喜欢靠窗的位置。",
                "source_turn_ids": ["t1"],
                "evidence_quotes": ["我坐窗边吧"],
            },
        ],
        "intentions": [
            {
                "owner": "user",
                "certainty": "plan",
                "status": "open",
                "text": "下周去爬山。",
                "target_date": "2026-01-05",
                "source_turn_ids": ["t2"],
                "evidence_quotes": ["下周去爬山"],
            },
        ],
        "commitments": [
            {
                "owner": "character",
                "status": "open",
                "text": "帮对方带那本书。",
                "target_date": None,
                "source_turn_ids": ["t2"],
            },
        ],
        "reflections": [
            {"text": "今天过得很慢。", "source_turn_ids": ["t1", "t2"]},
        ],
    }
    body.update(sections)
    return body


def parse(**sections) -> DailyDocument:
    """按固定归属日期和窗口解析一份模型输出。"""
    return DailyDocument.from_output(
        payload(**sections), memory_date=date(2026, 1, 1), source_window_ids=("w1", "w2"),
    )


def test_every_section_parses_with_its_enums_and_dates():
    document = parse()

    assert document.title == "雨停的那天"
    assert document.memory_date == date(2026, 1, 1)
    assert document.source_window_ids == ("w1", "w2")
    assert document.memorable_moments[0].kind is MomentKind.MILESTONE
    assert document.profile_facts[0].kind is ProfileFactKind.PREFERENCE
    assert document.profile_facts[0].evidence_quotes == ("我坐窗边吧",)
    intention = document.intentions[0]
    assert intention.owner is IntentionOwner.USER
    assert intention.certainty is IntentionCertainty.PLAN
    assert intention.status is IntentionStatus.OPEN
    assert intention.target_date == date(2026, 1, 5)
    assert document.commitments[0].target_date is None
    assert document.collect_source_turn_ids() == {"t1", "t2"}
    assert document.has_entries() is True


def test_omitted_sections_are_empty_arrays():
    document = parse(
        memorable_moments=None, profile_facts=None, intentions=None,
        commitments=None, reflections=None,
    )

    assert document.collect_entries() == ()
    assert document.has_entries() is False
    assert document.to_json()["reflections"] == []


def test_a_profile_fact_needs_a_quote():
    with pytest.raises(DailyOutputError):
        parse(profile_facts=[
            {"kind": "background", "text": "住在海边。", "source_turn_ids": ["t1"],
             "evidence_quotes": []},
        ])


def test_an_intention_needs_a_quote():
    with pytest.raises(DailyOutputError):
        parse(intentions=[
            {"owner": "user", "certainty": "wish", "status": "open", "text": "想去跳舞。",
             "target_date": None, "source_turn_ids": ["t1"], "evidence_quotes": ["  "]},
        ])


@pytest.mark.parametrize("target", ["2026-02-30", "明天", 20260105])
def test_a_target_date_must_be_iso_or_null(target):
    with pytest.raises(DailyOutputError):
        parse(commitments=[
            {"owner": "both", "status": "open", "text": "一起吃饭。",
             "target_date": target, "source_turn_ids": ["t1"]},
        ])


@pytest.mark.parametrize("sections", [
    {"memorable_moments": [{"kind": "重大事件", "text": "看海。", "source_turn_ids": ["t1"]}]},
    {"commitments": [{"owner": "everyone", "status": "open", "text": "带书。",
                      "target_date": None, "source_turn_ids": ["t1"]}]},
])
def test_an_unknown_enum_is_rejected(sections):
    with pytest.raises(DailyOutputError):
        parse(**sections)


def test_an_unknown_field_is_rejected():
    with pytest.raises(DailyOutputError):
        parse(weather="晴")

    with pytest.raises(DailyOutputError):
        parse(reflections=[{"text": "今天很好。", "source_turn_ids": ["t1"], "tone": "轻"}])


@pytest.mark.parametrize("refs", [[], ["t1", "t1"], [""], "t1"])
def test_source_turns_must_be_present_and_unique(refs):
    with pytest.raises(DailyOutputError):
        parse(reflections=[{"text": "今天很好。", "source_turn_ids": refs}])


def test_a_missing_title_is_rejected():
    with pytest.raises(DailyOutputError):
        parse(title="   ")


def test_json_round_trip_keeps_the_same_hash():
    document = parse()
    restored = DailyDocument.from_stored(document.to_json())

    assert restored == document
    assert restored.content_hash() == document.content_hash()


def test_the_hash_changes_when_the_body_changes():
    document = parse()
    other = parse(reflections=[{"text": "换了一句反思。", "source_turn_ids": ["t1"]}])

    assert document.content_hash() != other.content_hash()


def test_render_keeps_section_order_and_skips_empty_ones():
    document = parse(
        profile_facts=None, intentions=None, commitments=None,
    )
    rendered = document.render()

    assert rendered.startswith("# 雨停的那天\n\n日期：2026-01-01")
    assert "## 值得记住的时刻" in rendered
    assert "## 长期事实" not in rendered
    assert rendered.index("## 值得记住的时刻") < rendered.index("## 我的反思")


def test_render_hides_sources_unless_asked():
    document = parse()

    assert "来源：" not in document.render()
    with_evidence = document.render(include_evidence=True)
    assert "来源：t1" in with_evidence
    assert "证据原话：我坐窗边吧" in with_evidence


def test_render_marks_intention_and_commitment_progress():
    rendered = parse().render()

    assert "下周去爬山。（待继续，日期：2026-01-05）" in rendered
    assert "帮对方带那本书。（我的承诺，待继续）" in rendered


def test_stored_payload_that_does_not_parse_is_reported():
    document = parse().to_json()

    for broken in (
        {key: value for key, value in document.items() if key != "memory_date"},
        {**document, "memory_date": "不是日期"},
        {**document, "reflections": [{"text": "好。", "source_turn_ids": []}]},
    ):
        with pytest.raises(StoredPayloadError):
            DailyDocument.from_stored(broken)
