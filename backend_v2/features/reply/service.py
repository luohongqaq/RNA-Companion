"""为对话任务提供提示词组装、回复生成和原文重放入口。

组装结果冻结为文本，首次生成与重试都读取这份文本。采用阶段已有原文时直接解析，避免重复调用模型。
回复任务的状态、租约和候选结果的落库由对话模块管理。
"""

from .input_processor import ReplyInputProcessor
from .domain.llm import ReplyOutputError
from contracts.reply import ReplyDraft, ReplyRequest
from .domain.reply_input import ReplyInput
from .output_parser import ReplyOutputParser
from .writer import ReplyWriter


class ReplyService:
    """组装一次生成的提示词，再从提示词生成一条回复。

    首次生成与重试都读取已冻结的提示词，避免重新加载变化后的角色材料。
    生成阶段返回候选回复，采用阶段可以直接从已保存的模型原文恢复同一种结果。

    Args:
        input_processor: 把标识组装成一次生成的输入。
        writer: 生成器，真实模型或占位实现。
    """

    def __init__(self, input_processor: ReplyInputProcessor, writer: ReplyWriter) -> None:
        """接入提示词组装器和候选回复生成器。"""
        self._input_processor = input_processor
        self._writer = writer

    async def compose_prompt(self, request: ReplyRequest) -> str:
        """组装一次生成的完整提示词，写成可存档的文本。

        Args:
            request: 对话、回合和本次要回复的输入版本。

        Returns:
            规范化的 JSON 文本；原样交给 `produce_reply` 就能生成。

        Raises:
            ReplyContextTooLarge: 整份输入超过配置的上限。
        """

        reply_input = await self._input_processor.build(request)
        return reply_input.to_frozen_json()

    async def produce_reply(self, prompt: str) -> ReplyDraft:
        """从提示词文本生成一条回复。

        Args:
            prompt: `compose_prompt` 写下的文本。

        Returns:
            候选回复，包含正文、可选视觉信息和用于重放的原文。

        Raises:
            StoredPayloadError: 提示词无法从冻结格式中还原。
            JobExecutionError: 模型请求失败或输出无法采用。
            ReplyOutputError: 模型输出不是约定的形状。
            ReplyTruncatedError: 输出被截断。
        """

        reply_input = ReplyInput.from_frozen_json(prompt)
        return await self._writer.write(reply_input)

    def parse_reply(self, prompt: str, raw: str) -> ReplyDraft:
        """把模型原文读成草稿，不再调模型。

        采用阶段重试走这条路：原文已经是产物，从它重新解析出正文和视觉，
        缺失的视觉信息按这份冻结材料中的默认选项补齐。

        Args:
            prompt: `compose_prompt` 写下的冻结文本，角色材料在它里面。
            raw: 模型原文。

        Returns:
            候选回复。

        Raises:
            StoredPayloadError: 冻结的输入无法还原。
            ReplyOutputError: 原文不是约定的形状。
        """

        reply_input = ReplyInput.from_frozen_json(prompt)
        return ReplyOutputParser.read_reply(raw, reply_input.material)

    @staticmethod
    def extract_raw_output(error: Exception) -> str | None:
        """从模型输出错误取可留存的原文。"""
        return error.raw_output if isinstance(error, ReplyOutputError) else None
