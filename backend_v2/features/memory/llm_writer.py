"""将记忆提示词和材料组装为公共模型请求。

由运行时注入绑定厂商的聊天客户端。生成器收到响应后先保存用量，再检查正文。
"""

import logging
import time

from infrastructure.llm import LlmChatClient
from shared.llm import LlmMessage, LlmRequest, LlmResponse

from .domain.llm import MemoryLlmConfig
from .writer import MemoryWriter


logger = logging.getLogger("rna_companion.memory")


class LlmMemoryWriter(MemoryWriter):
    """真实模型生成：发一次请求，返回正文和用量。

    Args:
        client: 基础设施给的模型客户端。
        config: 这次生成用哪个模型、什么参数。
    """

    def __init__(self, client: LlmChatClient, config: MemoryLlmConfig) -> None:
        """绑定模型客户端和本次生成使用的配置。

        Args:
            client: 调用记忆生成模型的客户端。
            config: 模型名称与生成参数。
        """
        self._client = client
        self._config = config

    async def write(self, messages: tuple[LlmMessage, ...]) -> LlmResponse:
        """调用一次记忆模型并返回响应。

        Args:
            messages: 固定的初始请求及本次采样的多轮纠错历史。

        Returns:
            模型名称、正文和输入输出用量，未提供的计数为空。

        Raises:
            JobExecutionError: 模型服务请求失败。
        """

        request = LlmRequest(
            model=self._config.model,
            messages=messages,
            temperature=self._config.temperature,
            max_output_tokens=self._config.max_output_tokens,
            timeout_seconds=self._config.timeout_seconds,
            reasoning_effort=self._config.reasoning_effort,
        )
        started_at = time.monotonic()
        response = await self._client.generate(request)
        duration_ms = (time.monotonic() - started_at) * 1000
        usage = response.usage
        logger.info(
            "memory.llm_usage model=%s messages=%s prompt_tokens=%s completion_tokens=%s "
            "finish_reason=%s duration_ms=%.0f",
            response.model,
            len(request.messages),
            usage.input_tokens if usage else None,
            usage.output_tokens if usage else None,
            response.finish_reason,
            duration_ms,
        )
        return response
