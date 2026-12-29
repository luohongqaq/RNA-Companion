"""验证模型调用公共数据的默认值、不可变性与缺失字段语义。"""

from dataclasses import FrozenInstanceError, replace

import pytest

from shared.llm import LlmMessage, LlmRequest, LlmResponse, LlmUsage


def test_message_accepts_empty_text_but_requires_a_role():
    assert LlmMessage("assistant", "").content == ""
    with pytest.raises(ValueError):
        LlmMessage(" ", "测试")
    with pytest.raises(ValueError):
        LlmMessage("user", [])


def test_request_preserves_order_and_distinguishes_default_from_disabled():
    messages = (LlmMessage("system", "写日记"), LlmMessage("user", "今天下雨了"))
    request = LlmRequest("model", messages)
    assert request.messages == messages
    assert request.json_mode is True
    assert request.reasoning_effort is None
    assert replace(request, reasoning_effort="disabled").reasoning_effort == "disabled"
    plain = replace(request, reasoning_effort="low", temperature=0, json_mode=False)
    assert (plain.reasoning_effort, plain.temperature, plain.json_mode) == ("low", 0, False)
    assert request.reasoning_effort is None
    with pytest.raises(FrozenInstanceError):
        request.messages[0].content = "修改"


@pytest.mark.parametrize("changes", [
    {"model": " "}, {"messages": ()}, {"messages": [LlmMessage("user", "测试")]},
    {"messages": ("文本",)}, {"max_output_tokens": 0}, {"max_output_tokens": True},
    {"timeout_seconds": -1}, {"timeout_seconds": float("inf")}, {"temperature": float("nan")},
    {"reasoning_effort": " "}, {"json_mode": 1},
])
def test_invalid_request(changes):
    request = LlmRequest("model", (LlmMessage("user", "测试"),))
    with pytest.raises(ValueError):
        replace(request, **changes)


def test_missing_content_and_partial_usage_are_independent():
    response = LlmResponse("model", None, "length", LlmUsage(input_tokens=10, output_tokens=0))
    assert response.content is None and response.finish_reason == "length"
    assert response.usage.output_tokens == 0
    assert response.usage.total_tokens is None
    assert LlmResponse("model", "{}", "stop").usage is None
    assert LlmUsage(total_tokens=9).input_tokens is None


@pytest.mark.parametrize("count", [-1, True, 1.5, "1"])
def test_invalid_usage(count):
    with pytest.raises(ValueError):
        LlmUsage(total_tokens=count)
