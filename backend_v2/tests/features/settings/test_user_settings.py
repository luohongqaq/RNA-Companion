"""验证表单分组、用户覆盖值和业务装配参数。"""

import pytest

from contracts.settings import UNSET, ModelBinding, ProviderSettings, UserSettingsSnapshot
from features.settings import SettingsService
from features.settings.domain.user_settings import UserSettings
from shared.errors import InvalidInputError


def test_missing_and_explicit_null_have_different_overrides():
    values = {"reply.temperature": None, "memory.generation_reasoning_effort": None}
    user = UserSettings.from_preferences(UserSettingsSnapshot("v1", {}, {}, values))
    assert user.reply.temperature is None
    assert user.reply.reasoning_effort is UNSET
    assert user.recall.enabled is True
    plan = user.to_plan()
    assert plan.changes["reply"] == {"temperature": None}
    assert plan.changes["memory"] == {"generation_reasoning_effort": None}
    assert plan.changes["recall"] == {}
    assert plan.changes["tts"] == {}


def test_recall_switch_and_shared_deadline_are_independent():
    values = {"recall.enabled": False, "recall.forced_submission_timeout_seconds": 4.5}
    settings = UserSettings.from_preferences(UserSettingsSnapshot("v1", {}, {}, values))
    assert not settings.recall.enabled
    plan = settings.to_plan()
    assert not plan.recall_enabled
    assert len(plan.fields["recall"]) == 8
    assert plan.changes["recall"] == {
        "forced_submission_timeout_seconds": 4.5,
        "user_profile_forced_submission_timeout_seconds": 4.5,
    }
    plan.changes["recall"].clear()
    assert settings.to_plan().changes["recall"]["forced_submission_timeout_seconds"] == 4.5
    assert values == {"recall.enabled": False, "recall.forced_submission_timeout_seconds": 4.5}


def test_models_are_bound_to_their_own_configurations():
    first = ProviderSettings("聊天", "https://a.example", "first-key")
    second = ProviderSettings("记忆", "https://b.example", "second-key")
    assignments = {
        "reply": ModelBinding("a", "first"),
        "compaction": ModelBinding("b", "second"),
        "generation": ModelBinding("b", "second"),
        "review": ModelBinding("a", "first"),
        "daily": ModelBinding("a", "first"),
        "search": ModelBinding("b", "second"),
        "summary": ModelBinding("a", "first"),
    }
    values = {"conversation.turn_input_limit": 2000, "tts.enabled": True}
    saved = UserSettingsSnapshot("v1", {"a": first, "b": second}, assignments, values, "voice-key")
    user = UserSettings.from_preferences(saved)
    plan = user.to_plan()
    assert plan.reply.base_url == first.base_url and plan.reply.model == "first"
    assert plan.search.base_url == second.base_url and plan.search.model == "second"
    assert plan.summary.base_url == first.base_url and plan.summary.model == "first"
    assert plan.changes["reply"] == {"model": "first"}
    assert plan.changes["conversation"] == {"turn_input_limit": 2000}
    assert plan.changes["memory"]["generation_base_url"] == second.base_url
    assert plan.changes["memory"]["review_url"] == first.base_url
    assert plan.changes["memory"]["daily_model"] == "first"
    assert plan.changes["compaction"] == {
        "base_url": second.base_url, "api_key": second.api_key, "model": "second",
    }
    assert plan.changes["tts"] == {"enabled": True, "qwen_api_key": "voice-key"}
    assert "voice_key" not in plan.fields["tts"]
    for secret in ("first-key", "second-key", "voice-key"):
        assert secret not in repr(user)
        assert secret not in repr(plan)


@pytest.mark.parametrize("key,value", [
    ("reply.timeout_seconds", 30),
    ("reply.temperature", True),
    ("memory.pool_size", "2"),
    ("memory.review_reasoning_effort", "unknown"),
    ("recall.total_timeout_seconds", float("inf")),
    ("recall.enabled", 1),
    ("recall.user_profile_forced_submission_timeout_seconds", 5),
    ("tts.voice_key", "secret"),
    ("tts.qwen_api_key", "secret"),
    ("tts.enabled", None),
    ("tts.max_text_length", True),
    ("tts.gpt_sovits_base_url", "file:///audio"),
    ("unknown.enabled", True),
])
def test_rejects_unsupported_or_invalid_fields(key, value):
    with pytest.raises(InvalidInputError):
        SettingsService.prepare(UserSettingsSnapshot("v1", {}, {}, {key: value}))
