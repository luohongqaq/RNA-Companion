"""验证不同模型适配器的聊天参数和响应转换。"""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from openai.types.chat import ChatCompletion

from infrastructure.llm.providers import OpenAICompatibleAdapter, ZhipuAdapter, select_provider
from shared.errors import PermanentFailure
from shared.llm import LlmMessage, LlmRequest, LlmResponse, LlmUsage


REQUEST = LlmRequest("glm-5.3-flash", (LlmMessage("system", "生成"), LlmMessage("user", "材料")))


@pytest.mark.parametrize("effort", ["disabled", "low", None])
def test_siliconflow_hosted_gemma_keeps_json_without_local_template(effort):
    request = replace(REQUEST, model="google/gemma-4-26B-A4B-it", temperature=0.8,
                      max_output_tokens=4096, reasoning_effort=effort)
    adapter = select_provider(None, "api.siliconflow.com")
    params = adapter.build_request(request)
    assert params["response_format"] == {"type": "json_object"}
    assert params["model"] == request.model
    assert params["temperature"] == 0.8 and params["max_tokens"] == 4096
    assert "reasoning_effort" not in params
    if effort is None:
        assert "extra_body" not in params
    else:
        assert params["extra_body"] == {"enable_thinking": effort == "low"}
    assert select_provider("siliconflow", None).build_request(request) == params
    if effort:
        local = select_provider(None, "localhost").build_request(request)
        assert "chat_template_kwargs" in local["extra_body"]
        assert "reasoning_effort" in adapter.build_request(replace(request, model="other"))


@pytest.fixture(params=[OpenAICompatibleAdapter, ZhipuAdapter])
def adapter(request):
    return request.param()


def test_request_keeps_order_and_omits_defaults_and_local_timeout(adapter):
    params = adapter.build_request(replace(REQUEST, timeout_seconds=120))
    assert params == {
        "model": "glm-5.3-flash",
        "messages": [{"role": "system", "content": "生成"}, {"role": "user", "content": "材料"}],
        "response_format": {"type": "json_object"},
    }


def test_text_request_preserves_zero_temperature_and_explicit_effort(adapter):
    params = adapter.build_request(replace(
        REQUEST, reasoning_effort="low", temperature=0, max_output_tokens=16000, json_mode=False,
    ))
    assert params["reasoning_effort"] == "low"
    assert params["temperature"] == 0
    assert params["max_tokens"] == 16000
    assert "response_format" not in params and "extra_body" not in params


def test_disabled_uses_provider_specific_fields():
    request = replace(REQUEST, model="glm-4.7", reasoning_effort="disabled")
    generic = OpenAICompatibleAdapter().build_request(request)
    assert generic["reasoning_effort"] == "none"
    assert "extra_body" not in generic
    zhipu = ZhipuAdapter().build_request(request)
    assert zhipu["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "reasoning_effort" not in zhipu


@pytest.mark.parametrize("model", ["gemma4-27b", "google/gemma-4-27b", "Gemma-4-26B"])
def test_gemma_models_use_chat_template_kwargs_for_thinking(model):
    adapter = OpenAICompatibleAdapter()
    disabled = adapter.build_request(replace(REQUEST, model=model, reasoning_effort="disabled"))
    assert disabled["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert "reasoning_effort" not in disabled

    low = adapter.build_request(replace(REQUEST, model=model, reasoning_effort="low"))
    assert low["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}
    assert low["reasoning_effort"] == "low"


@pytest.mark.parametrize("model", ["glm-5.4", "glm-5.3", "GLM-5.3-FLASH", "glm-5.3-flashx"])
def test_reject_disabled_when_model_requires_thinking(model):
    with pytest.raises(PermanentFailure) as caught:
        ZhipuAdapter().build_request(replace(REQUEST, model=model, reasoning_effort="disabled"))
    assert caught.value.model == model


def test_parse_real_sdk_shape_preserves_first_choice_and_reported_total(adapter):
    response = ChatCompletion(
        id="test", created=1, model="resolved-version", object="chat.completion",
        choices=[
            {"index": 0, "finish_reason": "length", "message": {"role": "assistant", "content": "半段"}},
            {"index": 1, "finish_reason": "stop", "message": {"role": "assistant", "content": "第二条"}},
        ],
        usage={"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 15},
    )
    assert adapter.parse_response(response, "requested") == LlmResponse(
        "requested", "半段", "length", LlmUsage(10, 3, 15),
    )


def test_empty_choices_do_not_discard_partial_usage(adapter):
    response = SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=12, completion_tokens=0))
    assert adapter.parse_response(response, "m") == LlmResponse("m", None, None, LlmUsage(12, 0))


def test_missing_usage_preserves_finish_reason(adapter):
    choice = SimpleNamespace(finish_reason="content_filter", message=SimpleNamespace(content=None))
    assert adapter.parse_response(SimpleNamespace(choices=[choice]), "m") == LlmResponse(
        "m", None, "content_filter", None,
    )


def test_invalid_usage_fields_do_not_lose_valid_content(adapter):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))],
        usage=SimpleNamespace(prompt_tokens=True, completion_tokens=-2, total_tokens=20),
    )
    assert adapter.parse_response(response, "m") == LlmResponse("m", "{}", None, LlmUsage(total_tokens=20))
