"""用本地构造的 SDK 异常验证请求失败分类与诊断信息。"""

import asyncio

import httpx
import pytest
from openai import (
    APIConnectionError, APIResponseValidationError, APIStatusError, APITimeoutError,
    AuthenticationError, RateLimitError,
)

from pydantic import SecretStr

from infrastructure.llm import LlmClientFactory, LlmConnection, LlmFailureClassifier
from shared.errors import PermanentFailure, TemporaryFailure
from shared.jobs import JobFailure


def response(status, host="example.invalid"):
    request = httpx.Request("POST", f"https://{host}/chat/completions?secret=private")
    return httpx.Response(status, request=request)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 409, 422, 429, 500, 503, 599])
def test_http_classification(status):
    error = APIStatusError("private", response=response(status), body=None)
    failure = LlmFailureClassifier.classify(error, "model")
    expected = PermanentFailure if status in (400, 401, 403, 404, 422) else TemporaryFailure
    assert isinstance(failure, expected)
    assert failure.status_code == status
    assert failure.provider_code is None
    assert "private" not in str(failure)


@pytest.mark.parametrize(("code", "permanent"), [
    ("1113", True), (1113, True), ("1309", True), ("1302", False),
    ("1305", False), ("1308", False), ("insufficient_quota", True),
    ("insufficient_balance", True),
])
def test_quota_and_throttling_share_http_status(code, permanent):
    error = RateLimitError(
        "private", response=response(429, "open.bigmodel.cn"),
        body={"code": code, "message": "private"},
    )
    failure = LlmFailureClassifier.classify(error, "glm-5.3-flash")
    record = JobFailure.from_exception(failure, stage="generate", attempt=1)
    assert record.is_permanent is permanent
    assert record.error == "RateLimitError"
    assert record.status_code == 429
    assert record.provider_code == str(code)
    assert record.model == "glm-5.3-flash"
    assert "private" not in str(record.to_json())


def test_numeric_code_is_scoped_to_provider():
    error = RateLimitError("private", response=response(429), body={"code": "1113"})
    assert isinstance(LlmFailureClassifier.classify(error, "m"), TemporaryFailure)


@pytest.mark.parametrize(("host", "provider", "expected"), [
    ("proxy.invalid", "zhipu", PermanentFailure),
    ("open.bigmodel.cn", "openai_compatible", TemporaryFailure),
    ("open.bigmodel.cn", None, PermanentFailure),
    ("open.bigmodel.cn.invalid", None, TemporaryFailure),
])
def test_factory_prefers_explicit_provider_over_host(host, provider, expected):
    connection = LlmConnection(f"https://{host}:443/api/v4", SecretStr("test"), provider=provider)
    clients = LlmClientFactory({"memory": connection})
    error = RateLimitError("private", response=response(429, host), body={"code": 1113})
    failure = LlmFailureClassifier.classify(error, "glm-5.3-flash", adapter=clients.adapter("memory"))
    assert isinstance(failure, expected)
    assert failure.provider_code == "1113"


def test_gateway_can_use_different_protocol_rules_for_two_purposes():
    endpoint, key = "https://proxy.invalid/v1", SecretStr("test")
    clients = LlmClientFactory({
        "reply": LlmConnection(endpoint, key, provider="openai_compatible"),
        "memory": LlmConnection(endpoint, key, provider="zhipu"),
    })
    assert clients.adapter("reply").classify_failure("1113") is None
    assert clients.adapter("memory").classify_failure("1113")[0] is PermanentFailure
    assert clients.adapter("memory").classify_failure("insufficient_quota")[0] is PermanentFailure
    assert clients.adapter("memory").classify_failure("unknown") is None


def test_unknown_explicit_provider_fails_during_assembly():
    with pytest.raises(ValueError, match="未支持"):
        LlmClientFactory({"reply": LlmConnection("https://proxy.invalid", SecretStr("test"), "typo")})


@pytest.mark.parametrize(("host", "code"), [
    ("open.bigmodel.cn", 1211), ("example.invalid", "model_not_found"),
])
def test_nested_provider_code_precedes_generic_status(host, code):
    error = APIStatusError("private", response=response(400, host), body={"error": {"code": code}})
    failure = LlmFailureClassifier.classify(error, "model")
    assert isinstance(failure, PermanentFailure)
    assert "模型不存在" in str(failure)
    assert failure.provider_code == str(code)


@pytest.mark.parametrize("code", ["private data", "x" * 65, {"message": "private"}, True])
def test_malformed_provider_code_is_not_saved(code):
    error = AuthenticationError("private", response=response(401), body={"error": {"code": code}})
    failure = LlmFailureClassifier.classify(error, "m")
    assert isinstance(failure, PermanentFailure)
    assert failure.provider_code is None
    assert failure.error_type == "AuthenticationError"


@pytest.mark.parametrize(("error", "reason"), [
    (APITimeoutError(response(200).request), "超时"),
    (TimeoutError("private"), "超时"),
    (APIConnectionError(request=response(200).request), "连接失败"),
    (ConnectionError("private"), "连接失败"),
    (APIResponseValidationError(response(200), {"message": "private"}), "格式异常"),
])
def test_request_failures_are_temporary(error, reason):
    failure = LlmFailureClassifier.classify(error, "m")
    assert isinstance(failure, TemporaryFailure)
    assert reason in str(failure)
    assert failure.error_type == type(error).__name__
    assert "private" not in str(failure)


@pytest.mark.parametrize("error", [
    TypeError("bug"), asyncio.CancelledError(),
    APIStatusError("unclassified", response=response(418), body=None),
])
def test_unclassified_errors_propagate_unchanged(error):
    with pytest.raises(type(error)) as caught:
        LlmFailureClassifier.classify(error, "m")
    assert caught.value is error
