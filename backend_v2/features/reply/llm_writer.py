"""调用真实模型，把客户端结果交给回复解析器。

生成器使用冻结输入中的消息和运行时提供的参数发起请求，记录模型用量并区分调用失败和输出错误。
输入预算由组装器检查，客户端生命周期由运行时管理，生成器不提交回复。
"""

import logging
import time

from infrastructure.llm import LlmChatClient
from shared.llm import LlmMessage, LlmRequest

from .domain.llm import ReplyLlmConfig
from contracts.reply import ReplyDraft
from .domain.reply_input import ReplyInput
from .output_parser import ReplyOutputParser
from .writer import ReplyWriter


logger = logging.getLogger("rna_companion.reply")


class LlmReplyWriter(ReplyWriter):
    """用真实模型产出一条候选回复。

    组装和预算都在上游做完，消息就在输入里；这里只负责发出去、按约定读回来。

    Args:
        client: 基础设施给的模型客户端。
        config: 这次生成用哪个模型、什么参数。
    """

    def __init__(self, client: LlmChatClient, config: ReplyLlmConfig) -> None:
        """接入模型客户端及本次回复使用的生成参数。"""
        self._client = client
        self._config = config

    async def write(self, input: ReplyInput) -> ReplyDraft:
        """让模型生成一条候选回复。

        Args:
            input: 组装好的输入，里面已经有排好的消息。

        Returns:
            候选回复。

        Raises:
            JobExecutionError: 公共模型客户端已分类的请求失败。
            ReplyTruncatedError: 回复被输出上限截断。
            ReplyOutputError: 返回内容不符合输出契约。
        """

        # 冻结消息按原顺序发送。回复未设置思考强度时沿用原来的关闭语义。
        config = self._config
        request = LlmRequest(
            model=config.model,
            messages=tuple(LlmMessage(message.role, message.content) for message in input.messages),
            temperature=config.temperature,
            max_output_tokens=config.max_output_tokens,
            timeout_seconds=config.timeout_seconds,
            reasoning_effort="disabled" if config.reasoning_effort is None else config.reasoning_effort,
        )
        started_at = time.monotonic()
        response = await self._client.generate(request)
        duration_ms = (time.monotonic() - started_at) * 1000
        usage = response.usage
        # 真实用量和本地估算的差记下来，分词器口径要不要校准靠它判断。
        logger.info(
            "reply.usage model=%s messages=%s prompt_tokens=%s completion_tokens=%s "
            "estimated_tokens=%s finish_reason=%s duration_ms=%.0f",
            response.model,
            len(request.messages),
            usage.input_tokens if usage else None,
            usage.output_tokens if usage else None,
            input.estimated_tokens,
            response.finish_reason,
            duration_ms,
        )
        return ReplyOutputParser.read_reply(
            response.content, input.material, finish_reason=response.finish_reason, model=response.model,
        )
