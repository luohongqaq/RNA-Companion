"""提示词的拼装：各段都在，称呼替换只动占位符。"""

from features.context_compaction.prompts import GENERATION_PROMPT
from features.context_compaction.input_processor import CompactionInputProcessor


def test_the_prompt_keeps_every_section():
    for heading in ("## 写什么", "## 纪律", "## 篇幅", "## 输出"):
        assert heading in GENERATION_PROMPT
    assert "交卷前自查" in GENERATION_PROMPT


def test_the_schema_keeps_the_required_fields():
    for field in ('"summary"', '"commitments"', '"keywords"', '"latest_topic"'):
        assert field in GENERATION_PROMPT


def test_the_prompt_asks_for_first_person():
    assert "第一人称" in GENERATION_PROMPT
    assert '"我"指你自己' in GENERATION_PROMPT


def test_the_prompt_points_at_the_allowed_refs():
    assert "allowed_source_refs" in GENERATION_PROMPT


def test_the_appellation_is_substituted():
    prompt = CompactionInputProcessor.rendered_prompt("阿凛")

    assert "{{ user_name }}" not in prompt
    assert "阿凛" in prompt


def test_an_empty_appellation_leaves_no_placeholder():
    prompt = CompactionInputProcessor.rendered_prompt("")

    assert "{{ user_name }}" not in prompt