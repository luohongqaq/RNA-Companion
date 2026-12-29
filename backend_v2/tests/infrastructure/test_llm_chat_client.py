"""验证一次模型调用的协议转换、异常边界和工厂连接生命周期。"""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from openai import AsyncOpenAI, RateLimitError
from pydantic import SecretStr

from infrastructure.llm import LlmChatClient, LlmClientFactory, LlmConnection
from infrastructure.llm.providers import OpenAICompatibleAdapter, ZhipuAdapter
from shared.errors import PermanentFailure, TemporaryFailure
from shared.llm import LlmMessage, LlmRequest, LlmResponse, LlmUsage


REQUEST = LlmRequest("glm-5.3-flash", (LlmMessage("user", "测试"),), reasoning_effort="low")


def sdk_with_transport(handler):
    """运行真实 SDK 编解码，所有 HTTP 请求只交给本地回调。"""
    return AsyncOpenAI(
        base_url="https://proxy.invalid/v1", api_key="test", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def test_generate_through_sdk_preserves_usage_without_choices():
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 1,
            "model": "glm-5.3-flash", "choices": [],
            "usage": {"prompt_tokens": 12, "completion_tokens": 0, "total_tokens": 12},
        })

    async with sdk_with_transport(respond) as sdk:
        result = await LlmChatClient(sdk, ZhipuAdapter()).generate(REQUEST)
    assert requests == [{
        "model": REQUEST.model, "messages": [{"role": "user", "content": "测试"}],
        "reasoning_effort": "low", "response_format": {"type": "json_object"},
    }]
    assert result == LlmResponse(REQUEST.model, None, None, LlmUsage(12, 0, 12))


@pytest.mark.parametrize(("adapter", "expected"), [
    (ZhipuAdapter(), PermanentFailure), (OpenAICompatibleAdapter(), TemporaryFailure),
])
async def test_same_gateway_uses_bound_provider_without_retry(adapter, expected):
    respond = Mock(return_value=httpx.Response(429, json={"error": {"code": "1113", "message": "private"}}))
    async with sdk_with_transport(respond) as sdk:
        with pytest.raises(expected) as caught:
            await LlmChatClient(sdk, adapter).generate(REQUEST)
    respond.assert_called_once()
    assert isinstance(caught.value.__cause__, RateLimitError)
    assert caught.value.provider_code == "1113"
    assert caught.value.model == REQUEST.model
    assert "private" not in str(caught.value)


@pytest.mark.parametrize("cancel", [False, True])
async def test_timeout_and_external_cancellation_are_distinct(cancel):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def wait(**kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    sdk = Mock()
    sdk.chat.completions.create = AsyncMock(side_effect=wait)
    client = LlmChatClient(sdk, ZhipuAdapter())
    request = replace(REQUEST, timeout_seconds=10 if cancel else 0.02)
    task = asyncio.create_task(client.generate(request))
    await asyncio.wait_for(started.wait(), 2)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(TemporaryFailure) as caught:
            await task
        assert isinstance(caught.value.__cause__, TimeoutError)
    assert stopped.is_set()
    sdk.chat.completions.create.assert_awaited_once()


async def test_invalid_model_settings_and_program_errors_are_not_retried():
    sdk = Mock()
    error = TypeError("bug")
    sdk.chat.completions.create = AsyncMock(side_effect=error)
    client = LlmChatClient(sdk, ZhipuAdapter())
    with pytest.raises(PermanentFailure):
        await client.generate(replace(REQUEST, reasoning_effort="disabled"))
    sdk.chat.completions.create.assert_not_awaited()
    with pytest.raises(TypeError) as caught:
        await client.generate(REQUEST)
    assert caught.value is error
    sdk.chat.completions.create.assert_awaited_once()


async def test_exception_releases_only_the_failed_binding(monkeypatch):
    sdk = Mock(close=AsyncMock())
    monkeypatch.setattr("infrastructure.llm.client_factory.AsyncOpenAI", Mock(return_value=sdk))
    factory = LlmClientFactory({})
    connection = LlmConnection("https://proxy.invalid/v1", SecretStr("test"))
    async with factory.bind({"reply": connection}) as reply:
        client = reply.chat_client("reply")
        with pytest.raises(RuntimeError, match="装配失败"):
            async with factory.bind({"summary": connection}) as summary:
                assert summary.chat_client("summary") is client
                raise RuntimeError("装配失败")
        sdk.close.assert_not_awaited()
    sdk.close.assert_awaited_once()


async def test_shared_bindings_keep_unchanged_connections_until_last_release(monkeypatch):
    original, replacement = Mock(close=AsyncMock()), Mock(close=AsyncMock())
    constructor = Mock(side_effect=[original, replacement])
    monkeypatch.setattr("infrastructure.llm.client_factory.AsyncOpenAI", constructor)
    factory = LlmClientFactory({})
    connection = LlmConnection("https://proxy.invalid/v1", SecretStr("old"))
    old = factory.bind({"reply": connection})
    new = factory.bind({"summary": replace(connection)})
    client = old.chat_client("reply")
    assert new.chat_client("summary") is client
    assert new.get_client(connection) is client
    assert new.get_client(replace(connection, api_key=SecretStr("new"))) is not client
    await old.close()
    original.close.assert_not_awaited()
    await new.close()
    original.close.assert_awaited_once()
    replacement.close.assert_awaited_once()


async def test_factory_shares_connections_and_closes_each_once(monkeypatch):
    raw, summary, reopened = (Mock(close=AsyncMock()) for _ in range(3))
    constructor = Mock(side_effect=[raw, summary, reopened])
    monkeypatch.setattr("infrastructure.llm.client_factory.AsyncOpenAI", constructor)
    connection = LlmConnection("https://proxy.invalid/v1", SecretStr("test"), provider="zhipu")
    factory = LlmClientFactory({
        "memory": connection, "reply": replace(connection),
        "summary": replace(connection, provider="openai_compatible"),
    })
    with pytest.raises(KeyError):
        factory.chat_client("missing")
    constructor.assert_not_called()
    chat = factory.chat_client("memory")
    assert factory.chat_client("reply") is chat
    assert constructor.call_count == 1
    assert constructor.call_args.kwargs["max_retries"] == 0
    assert factory.chat_client("summary") is not chat
    assert constructor.call_count == 2
    await factory.close()
    await factory.close()
    raw.close.assert_awaited_once()
    summary.close.assert_awaited_once()
    assert factory.chat_client("memory") is not chat
    assert constructor.call_count == 3
    await factory.close()
    reopened.close.assert_awaited_once()
