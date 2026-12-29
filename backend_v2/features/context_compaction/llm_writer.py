"""用公共模型客户端生成摘要。

压缩服务提供组装好的模型输入。这里负责调用模型并返回生成内容，
摘要结构与来源引用由压缩服务调用领域规则校验。
"""

import json
import logging
import time
from typing import Any

from infrastructure.llm import LlmChatClient
from shared.llm import LlmMessage, LlmRequest
from shared.llm_output import LlmOutputError

from .writer import CompactionWriter
from .domain.summary import CompactionLlmConfig


logger = logging.getLogger("rna_companion.context_compaction")


class LlmCompactionWriter(CompactionWriter):
    """真实模型生成：发一次请求，把正文原样交回。

    Args:
        client: 基础设施给的模型客户端。
        config: 这次生成用哪个模型、什么参数。
    """

    def __init__(self, client: LlmChatClient, config: CompactionLlmConfig) -> None:
        """绑定压缩模块独立的客户端和摘要参数。

        Args:
            client: 已绑定厂商适配器的聊天客户端。
            config: 本次生成使用的模型配置。
        """
        self._client = client
        self._config = config

    async def write(self, system_prompt: str, payload: dict[str, Any]) -> str:
        """生成一次摘要。

        Args:
            system_prompt: 已经替换过称呼的系统提示词。
            payload: 模型协议要求的输入。

        Returns:
            模型返回的正文。

        Raises:
            JobExecutionError: 公共客户端已分类的请求失败。
            LlmOutputError: 模型未正常结束或没有返回有效正文。
        """
        request = LlmRequest(
            model=self._config.model,
            messages=(
                LlmMessage("system", system_prompt),
                LlmMessage("user", json.dumps(payload, ensure_ascii=False, sort_keys=True)),
            ),
            temperature=self._config.temperature,
            max_output_tokens=self._config.max_output_tokens,
            reasoning_effort=self._config.reasoning_effort,
            timeout_seconds=self._config.timeout_seconds,
        )
        started_at = time.monotonic()
        response = await self._client.generate(request)
        duration_ms = (time.monotonic() - started_at) * 1000
        # 即使正文不能采用，本次响应也可能产生费用。
        usage = response.usage
        logger.info(
            "context.summary_usage model=%s messages=%s prompt_tokens=%s completion_tokens=%s "
            "finish_reason=%s duration_ms=%.0f",
            response.model,
            len(request.messages),
            usage.input_tokens if usage else None,
            usage.output_tokens if usage else None,
            response.finish_reason,
            duration_ms,
        )
        match response.finish_reason:
            case "length":
                raise LlmOutputError("摘要达到长度上限。", error_type="TruncatedOutput", model=response.model)
            case "stop" | None:
                if not response.content or not response.content.strip():
                    raise LlmOutputError("摘要正文为空。", error_type="EmptyOutput", model=response.model)
                return response.content
            case _:
                raise LlmOutputError("摘要生成未正常结束。", error_type="UnfinishedOutput", model=response.model)
