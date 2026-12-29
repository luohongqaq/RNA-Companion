"""模型生成：请求长什么样、返回怎么映射、失败怎么翻译。"""

import logging
from types import SimpleNamespace

import pytest

from features.reply.domain.llm import (
    ReplyLlmConfig,
    ReplyOutputError,
    ReplyTruncatedError,
)
from features.reply.domain.reply_input import ChatMessage, ReplyInput
from infrastructure.llm import LlmChatClient
from infrastructure.llm.providers import ZhipuAdapter
from shared.errors import TemporaryFailure
from features.reply.llm_writer import LlmReplyWriter
from tests.support.reply_inputs import character_material


class FakeCompletions:
    """记录请求并返回预置响应。"""

    def __init__(self, response=None, error=None) -> None:
        self.request = None
        self._response = response
        self._error = error

    async def create(self, **request):
        self.request = request
        if self._error is not None:
            raise self._error
        return self._response


def fake_client(response=None, error=None) -> LlmChatClient:
    """用模拟 SDK 构建公共聊天客户端。

    Args:
        response: 预置响应。
        error: 调用时抛出的异常。

    Returns:
        绑定智谱适配器的聊天客户端。
    """

    completions = FakeCompletions(response, error)
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return LlmChatClient(sdk, ZhipuAdapter())


def response_with(content: str, finish_reason: str | None = "stop", usage=True) -> SimpleNamespace:
    """造一个和 SDK 同形状的响应。

    Args:
        content: 模型返回的正文。
        finish_reason: 结束原因。
        usage: 是否带用量。

    Returns:
        带 choices 的响应对象。
    """

    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=finish_reason)
        ],
        usage=(
            SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
            if usage else None
        ),
    )


def reply_input(messages=(ChatMessage("user", "在吗"),)) -> ReplyInput:
    """造一份只带消息与材料的输入。

    Args:
        messages: 排好的消息。

    Returns:
        生成输入。
    """

    return ReplyInput(
        conversation_id="c1",
        turn_id="t1",
        input_version=1,
        material=character_material(),
        history=(),
        current_input=(),
        messages=tuple(messages),
        estimated_tokens=0,
        token_counter_version="test-v1",
    )


async def test_request_carries_model_messages_and_json_format():
    client = fake_client(response_with('{"response_zh": "我在。"}'))
    writer = LlmReplyWriter(
        client, ReplyLlmConfig(model="deepseek-chat", max_output_tokens=256),
    )

    await writer.write(reply_input())

    request = client._client.chat.completions.request
    assert request["model"] == "deepseek-chat"
    assert request["messages"] == [{"role": "user", "content": "在吗"}]
    assert request["response_format"] == {"type": "json_object"}
    assert request["max_tokens"] == 256
    # 没配温度就不传，交给服务端缺省。
    assert "temperature" not in request


async def test_reasoning_effort_is_sent_when_configured():
    client = fake_client(response_with('{"response_zh": "我在。"}'))
    writer = LlmReplyWriter(client, ReplyLlmConfig(model="glm-5.3-flashx", reasoning_effort="low"))

    await writer.write(reply_input())

    assert client._client.chat.completions.request["reasoning_effort"] == "low"
    assert "extra_body" not in client._client.chat.completions.request


async def test_missing_effort_asks_the_server_to_disable_thinking():
    client = fake_client(response_with('{"response_zh": "我在。"}'))
    writer = LlmReplyWriter(client, ReplyLlmConfig(model="deepseek-chat"))

    await writer.write(reply_input())

    assert client._client.chat.completions.request["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "reasoning_effort" not in client._client.chat.completions.request


async def test_produce_returns_draft_with_visual():
    client = fake_client(response_with(
        '{"response_zh": "我在。", "visual": {"pose_name": "正面自然站姿", "expression_name": "平静"}}'
    ))
    writer = LlmReplyWriter(client, ReplyLlmConfig(model="deepseek-chat"))

    draft = await writer.write(reply_input())

    assert draft.content == "我在。"
    assert draft.pose_name == "正面自然站姿"
    assert draft.expression_name == "平静"


async def test_raw_output_travels_with_the_draft():
    raw = '{"response_zh": "我在。", "visual": {"pose_name": "正面自然站姿", "expression_name": "平静"}}'
    writer = LlmReplyWriter(fake_client(response_with(raw)), ReplyLlmConfig(model="m"))

    draft = await writer.write(reply_input())

    assert draft.raw_output == raw


async def test_parse_failure_carries_the_raw_output():
    writer = LlmReplyWriter(fake_client(response_with("不是 JSON")), ReplyLlmConfig(model="m"))

    with pytest.raises(ReplyOutputError) as caught:
        await writer.write(reply_input())

    # 解析不出来的原文要挂在异常上，任务层会记进 reply_jobs.raw_output。
    assert caught.value.raw_output == "不是 JSON"


async def test_truncated_output_is_rejected_for_retry():
    client = fake_client(response_with('{"response_zh": "我在。"}', finish_reason="length"))
    writer = LlmReplyWriter(client, ReplyLlmConfig(model="m"))

    with pytest.raises(ReplyTruncatedError):
        await writer.write(reply_input())


async def test_transport_failure_becomes_a_business_error():
    writer = LlmReplyWriter(
        fake_client(error=ConnectionError("boom")), ReplyLlmConfig(model="m"),
    )

    with pytest.raises(TemporaryFailure):
        await writer.write(reply_input())


async def test_timeout_is_enforced():
    class Slow:
        async def create(self, **request):
            import asyncio

            await asyncio.sleep(1)
            return response_with("晚了")

    client = SimpleNamespace(chat=SimpleNamespace(completions=Slow()))
    writer = LlmReplyWriter(LlmChatClient(client, ZhipuAdapter()), ReplyLlmConfig(model="m", timeout_seconds=0.01))

    with pytest.raises(TemporaryFailure):
        await writer.write(reply_input())


async def test_usage_is_logged_next_to_the_estimate(caplog):
    client = fake_client(response_with('{"response_zh": "我在。"}'))
    writer = LlmReplyWriter(client, ReplyLlmConfig(model="deepseek-chat"))

    with caplog.at_level(logging.INFO, logger="rna_companion.reply"):
        await writer.write(reply_input())

    records = [record.getMessage() for record in caplog.records if "reply.usage" in record.getMessage()]
    assert len(records) == 1
    assert "prompt_tokens=10" in records[0] and "completion_tokens=5" in records[0]


async def test_empty_choices_is_an_output_failure():
    writer = LlmReplyWriter(
        fake_client(SimpleNamespace(choices=[], usage=None)), ReplyLlmConfig(model="deepseek-chat"),
    )

    with pytest.raises(ReplyOutputError, match="没有返回有效正文"):
        await writer.write(reply_input())
