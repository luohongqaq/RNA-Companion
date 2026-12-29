"""通过厂商适配器完成一次非流式模型调用。

客户端工厂绑定 SDK 连接和厂商规则。这里控制单次请求的超时并转换已识别的
请求异常，正文校验、用量保存和重试交给调用模块。
"""

import asyncio
import time
from collections import deque
from pathlib import Path

from openai import APIError, APITimeoutError, AsyncOpenAI

from shared.llm import LlmRequest, LlmResponse, LlmUsage
from shared.usage import current_usage_character

from .failure_classifier import LlmFailureClassifier
from .providers import LlmProviderAdapter
from .usage_store import SQLiteModelUsageStore


_samples = deque(maxlen=1000)
_usage_store: SQLiteModelUsageStore | None = None


def configure_usage_store(path: Path | None) -> None:
    """绑定或清除用于持久化模型调用与 token 用量的 SQLite 文件。

    Args:
        path: 日志数据库路径（通常为 `logs.sqlite3`）；传 None 时仅使用内存样本。
    """
    global _usage_store
    _usage_store = SQLiteModelUsageStore(path) if path is not None else None


def model_statistics(*, character_id: str | None = None) -> list[dict]:
    """按模型汇总调用次数、耗时和 token 用量，不记录消息和密钥。"""
    if _usage_store is not None:
        return _usage_store.summarize(character_id=character_id)

    groups: dict[str, dict] = {}
    for model, elapsed, status, usage, sample_character_id in tuple(_samples):
        if character_id is not None and sample_character_id != character_id:
            continue
        row = groups.setdefault(
            model,
            {
                "model": model,
                "count": 0,
                "failed": 0,
                "timeouts": 0,
                "seconds": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_hit_tokens": 0,
                "total_tokens": 0,
            },
        )
        row["count"] += 1
        row["seconds"] += elapsed
        row["failed"] += int(status != "ok")
        row["timeouts"] += int(status == "timeout")
        if usage is not None:
            input_tokens = usage.input_tokens or 0
            output_tokens = usage.output_tokens or 0
            row["input_tokens"] += input_tokens
            row["output_tokens"] += output_tokens
            row["cache_hit_tokens"] += usage.cache_hit_tokens or 0
            row["total_tokens"] += (
                usage.total_tokens if usage.total_tokens is not None else input_tokens + output_tokens
            )
    for row in groups.values():
        row["average"] = round(row.pop("seconds") / row["count"], 2)
    return list(groups.values())


class LlmChatClient:
    """复用工厂管理的连接，按同一套厂商规则收发请求。"""

    def __init__(self, client: AsyncOpenAI, adapter: LlmProviderAdapter) -> None:
        """绑定连接及其协议转换规则。

        Args:
            client: 由工厂负责关闭的 SDK 客户端。
            adapter: 当前连接选用的厂商适配器。
        """
        self._client = client
        self._adapter = adapter

    async def generate(self, request: LlmRequest) -> LlmResponse:
        """发送一次模型请求，保留空正文响应中可能存在的用量。

        Args:
            request: 业务模块构建的消息和生成参数。

        Returns:
            统一格式的模型响应。

        Raises:
            TemporaryFailure: 请求超时或服务暂时不可用。
            PermanentFailure: 参数、认证或权限等问题阻止请求完成。
            APIError: 分类器无法识别的 SDK 异常。
        """
        # 协议转换在请求异常边界之外，避免把本地错误当成网络故障。
        started = time.monotonic()
        status = "failed"
        usage: LlmUsage | None = None
        try:
            result = await self._send(request)
            status = "ok"
            usage = result.usage
            return result
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception as error:
            if isinstance(error.__cause__, (TimeoutError, APITimeoutError)):
                status = "timeout"
            raise
        finally:
            if status != "cancelled":
                elapsed = time.monotonic() - started
                character_id = current_usage_character()
                _samples.append((request.model, elapsed, status, usage, character_id))
                if _usage_store is not None:
                    _usage_store.record(
                        request.model, elapsed, status, usage, character_id=character_id
                    )

    async def _send(self, request: LlmRequest) -> LlmResponse:
        """执行一次调用并保留原有超时与错误分类。"""
        params = self._adapter.build_request(request)
        try:
            # None 不额外限时。外部取消由执行器处理，不触发任务重试。
            async with asyncio.timeout(request.timeout_seconds):
                response = await self._client.chat.completions.create(**params)
        except (APIError, TimeoutError, ConnectionError) as error:
            failure = LlmFailureClassifier.classify(error, request.model, adapter=self._adapter)
            raise failure from error

        return self._adapter.parse_response(response, request.model)
