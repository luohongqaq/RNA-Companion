"""定义两路选材共用的调用输入、响应和交卷回执。

具体的材料编号和终选内容由各分支维护。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from shared.llm import LlmMessage, LlmToolCall

class RecallReason(StrEnum):
    """召回结束时的业务原因，包含无需注入、空记忆库直出与选材结束分类。"""

    NO_MEMORY_NEEDED = "no_memory_needed"
    SELECTED = "selected"
    NO_RELEVANT_MEMORY = "no_relevant_memory"
    EMPTY_STORE = "empty_store"
    INCOMPLETE = "incomplete"


class SelectionReason(StrEnum):
    """区分无需记忆注入、选到材料、查无结果和未能完成核验。"""

    NO_MEMORY_NEEDED = "no_memory_needed"
    SELECTED = "selected"
    NO_RELEVANT_MEMORY = "no_relevant_memory"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True, kw_only=True)
class SelectionReceipt:
    """交卷回执，有校验错误时允许在剩余预算内纠正。

    Attributes:
        accepted: 终选提交是否通过校验。
        errors: 拒绝提交时的错误原因列表；通过时为空。
    """

    accepted: bool
    errors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """拒绝时必须告诉模型如何纠正，通过时不携带错误。"""
        if self.accepted == bool(self.errors):
            raise ValueError("通过时错误应为空，拒绝时需说明原因")


@dataclass(frozen=True, kw_only=True)
class SelectionStepInput:
    """选材模型单步调用的完整请求输入。

    Attributes:
        messages: 按时间顺序排列的完整对话消息（system、初始 user、历史 assistant/tool 与运行时预算更新）。
        tools: 本步允许模型调用的工具声明列表（强制交卷阶段仅包含 `finish_selection`）。
        timeout_seconds: 探索阶段传入当前剩余搜索秒数；强制交卷阶段传安全超时上限。
    """

    messages: tuple[LlmMessage, ...]
    tools: tuple[dict[str, Any], ...]
    timeout_seconds: float | None = None


@dataclass(frozen=True, kw_only=True)
class SelectionStepResponse:
    """选材模型单步调用返回的结构化输出。

    Attributes:
        assistant_text: 模型输出的正文文本（工具调用轮通常为空字符串）。
        reasoning_content: 思考模式下模型产出的推理正文，下一轮调用需原样回传。
        tool_calls: 模型本步提出的工具调用请求列表。
        finish_reason: 厂商返回的结束原因标记。
    """

    assistant_text: str = ""
    reasoning_content: str | None = None
    tool_calls: tuple[LlmToolCall, ...] = ()
    finish_reason: str | None = None

    def to_assistant_message(self) -> LlmMessage:
        """还原模型本步发言，下一轮原样携带工具调用和推理正文。

        Returns:
            可追加到选材历史的助手消息。
        """
        return LlmMessage(
            role="assistant", content=self.assistant_text,
            reasoning_content=self.reasoning_content, tool_calls=self.tool_calls,
        )
