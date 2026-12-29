"""验证各链提示词的材料名、称呼替换与输出协议。"""

import pytest

from features.memory.prompts import CORRECTION_PROMPT, event_rerank, render_prompt
from features.memory.production.daily.prompts import generation as daily_generation, review as daily_review
from features.memory.production.event.prompts import generation as event_generation, review as event_review
from features.memory.production.topic.prompts import generation as topic_generation, segmentation as topic_segmentation
from features.memory.production.topic.prompts import review as topic_review
from features.memory.production.topic.prompts.rules import TOPIC_RULES


WITH_APPELLATION = (
    (daily_generation, daily_generation.GENERATION_PROMPT),
    (daily_generation, daily_generation.REVISION_PROMPT),
    (daily_generation, daily_generation.ENTRY_CORRECTION_PROMPT),
    (daily_review, daily_review.REVIEW_PROMPT),
    (event_generation, event_generation.GENERATION_PROMPT),
    (event_review, event_review.REVIEW_PROMPT),
    (topic_generation, topic_generation.GENERATION_PROMPT),
    (topic_review, topic_review.REVIEW_PROMPT),
)


@pytest.mark.parametrize(("module", "prompt"), WITH_APPELLATION)
def test_the_prompt_version_is_recorded(module, prompt):
    assert module.PROMPT_VERSION
    assert "{{ user_name }}" in prompt


@pytest.mark.parametrize(("module", "prompt"), WITH_APPELLATION)
def test_the_appellation_replaces_every_placeholder(module, prompt):
    rendered = render_prompt(prompt, "阿凛")

    assert "{{ user_name }}" not in rendered
    assert rendered.count("阿凛") == prompt.count("{{ user_name }}")


@pytest.mark.parametrize(("module", "prompt"), WITH_APPELLATION)
def test_an_empty_appellation_falls_back_to_you(module, prompt):
    rendered = render_prompt(prompt, "   ")

    assert "{{ user_name }}" not in rendered
    assert "你" in rendered


@pytest.mark.parametrize(("module", "prompt"), WITH_APPELLATION)
def test_no_prompt_keeps_the_old_session_names(module, prompt):
    for old in ("SESSION_META", "SESSION_TURNS", "SESSION_MESSAGES", "source_session_ids"):
        assert old not in prompt


def test_the_daily_generation_prompt_names_the_window_materials():
    prompt = daily_generation.GENERATION_PROMPT

    for key in (
        "CHARACTER_CONTEXT", "WINDOW_META", "WINDOW_TURNS", "BASE_DAILY",
        "EARLIER_DATE_TURNS", "CONTINUATION_EPISODE_SUMMARY", "INHERITED_CONTEXT",
        "ALLOWED_SOURCE_TURN_IDS", "PREVIOUS_ERRORS",
    ):
        assert key in prompt


@pytest.mark.parametrize("branch", [
    daily_generation.REPLAY_CORRECTIONS,
    daily_generation.CORRECTIONS_CHECK,
    daily_generation.REPLAY_OUTPUT_CHECK,
    daily_generation.PUBLISHED_CORRECTIONS,
])
def test_every_daily_correction_branch_names_the_window_materials(branch):
    assert "SESSION" not in branch


@pytest.mark.parametrize("prompt", [daily_generation.GENERATION_PROMPT, daily_review.REVIEW_PROMPT])
def test_daily_keeps_the_character_viewpoint_with_natural_pronouns(prompt):
    rendered = render_prompt(prompt, "阿凛")
    assert "阿凛" in rendered and "他、她" in rendered
    assert "第三人称" not in rendered


def test_daily_review_preserves_supported_observations_and_limits_inference():
    prompt = render_prompt(daily_review.REVIEW_PROMPT, "阿凛")
    assert "不要仅因它是阶段性的而删改或移栏" in prompt
    assert "一次反应不能证明固定偏好" in prompt
    assert "底稿中仍有效的内容" in prompt
    assert "不把没写到的话题补成流水账" in prompt


def test_daily_review_keeps_role_reflections_and_explains_edits_outside_the_diary():
    prompt = render_prompt(daily_review.REVIEW_PROMPT, "阿凛")
    assert "只修正断言，保留角色自己的想法和语气" in prompt
    assert "修订理由只写入 issues 的 description" in prompt
    assert "双方发言共用该编号" in prompt


def test_the_daily_review_prompt_declares_the_three_results():
    prompt = daily_review.REVIEW_PROMPT

    for result in ("pass", "revised", "reject"):
        assert f'"review_result":"{result}"' in prompt
    assert "changes" in prompt and "entry_id" in prompt
    assert "approved_daily" not in prompt
    assert "source_window_ids" in prompt


def test_the_event_prompt_names_its_materials_and_numbering():
    prompt = event_generation.GENERATION_PROMPT

    for key in ("WINDOW_TURNS", "SAME_DAY_EVENT_CARDS", "INHERITED_CONTEXT", "PREVIOUS_ERRORS"):
        assert key in prompt
    assert "source_turn_ids 均为 JSON 整数数组" in prompt
    assert "turn 是本次请求内的整数编号" in prompt
    assert "window_id" not in prompt
    assert "events" in prompt and "plans" in prompt and "forgetfulness" in prompt


def test_the_event_review_prompt_is_standalone_and_shares_common_rules():
    prompt = event_review.REVIEW_PROMPT

    generation = event_generation.GENERATION_PROMPT
    assert "你是对话事件提取员" in generation and "CANDIDATES" not in generation
    assert "## 提取任务" not in prompt
    assert generation.partition("## 一、")[2] == prompt.partition("## 一、")[2]
    assert "你是事件卡合稿编辑" in prompt
    assert "你是对话事件提取员" not in prompt
    for key in ("CANDIDATES", "WINDOW_TURNS", "SAME_DAY_EVENT_CARDS", "INHERITED_CONTEXT", "PREVIOUS_ERRORS"):
        assert key in prompt
    assert "events" in prompt and "plans" in prompt and "forgetfulness" in prompt
    assert "window_id" not in prompt


def test_shared_correction_prompt_is_defined():
    for key in ("纠正上次输出", "上一轮助手回复", "PREVIOUS_ERRORS"):
        assert key in CORRECTION_PROMPT


def test_the_topic_prompt_names_its_materials_and_operations():
    prompt = topic_generation.GENERATION_PROMPT

    for key in ("MIN_DISTINCT_DAYS", "BATCH_CARDS", "CANDIDATE_HISTORICAL_CARDS", "CANDIDATE_TOPICS",
                "pending_event_card_ids", "linked_topic_id", '"event_card_ids"'):
        assert key in prompt
    for operation in ("merge_evidence", '"update"', '"add"', '"operation_id"', '"entry"'):
        assert operation in prompt
    for removed in ("entry_position", "revise_event", "correct_event", "add_event", "acquire_time",
                    "DISCUSSION_DAYS", "GROUPS", "TOPIC_CARDS", "EVENT_CARDS"):
        assert removed not in prompt
    assert "message_id" not in prompt
    assert "消息编号" not in prompt
    assert "回合编号" in prompt


def test_topic_generation_and_review_share_settlement_and_state_rules():
    for prompt in (topic_generation.GENERATION_PROMPT, topic_review.REVIEW_PROMPT):
        assert prompt.count(TOPIC_RULES) == 1
    assert "MIN_DISTINCT_DAYS" in TOPIC_RULES
    assert "pending_event_card_ids" in TOPIC_RULES
    assert "现状无需逐项复述" in TOPIC_RULES
    assert "CANDIDATE.pending_event_card_ids" in topic_review.REVIEW_PROMPT
    assert "合法暂存的卡不会出现在 AFTER" in topic_review.REVIEW_PROMPT


def test_the_topic_correction_and_state_checks_are_kept():
    assert "USER_CORRECTIONS" in topic_generation.USER_CORRECTIONS_PROMPT
    assert "current_state" in topic_generation.CURRENT_STATE_CHECK_PROMPT


def test_the_segmentation_prompt_declares_the_segment_protocol():
    prompt = topic_segmentation.SEGMENTATION_PROMPT

    assert topic_segmentation.PROMPT_VERSION
    for key in ("DAY_BLOCKS", "WINDOW_END_DATE", "MAX_SEGMENT_BLOCKS", "cut_end_date"):
        assert key in prompt
    assert '"segments"' in prompt


def test_the_rerank_instructions_are_kept_for_the_offline_comparison():
    assert event_rerank.PROMPT_VERSION
    assert "same specific affair" in event_rerank.NAME_RERANK_INSTRUCTION
    assert "same specific ongoing affair" in event_rerank.CONTENT_RERANK_INSTRUCTION
