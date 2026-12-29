"""定义在线记忆召回各阶段统一的模型调用抽象端口。

整个在线召回链路（首轮预检索查询生成、多步选材探索、强制交卷与最终总结）
统一通过 `RecallWriter` 调用底层模型，具体适配器实现在 `llm_writer.py`，
单元测试可注入确定性替身。
"""

from abc import ABC, abstractmethod

from .branches.memory.domain.preparation import PreflightQueryInput, RecallQueryRecord
from .domain.selection import SelectionStepInput, SelectionStepResponse
from .domain.summary import RecallSummaryInput, RecallSummaryResponse


class RecallWriter(ABC):
    """在线记忆召回全链路共用的模型调用端口。"""

    @abstractmethod
    async def generate_preflight_query(
        self, preflight_query_input: PreflightQueryInput,
    ) -> RecallQueryRecord:
        """第一阶段：根据完整对话上下文生成首屏语义查询词或返回 `query=None` 跳过预检索。

        Args:
            preflight_query_input: 包含系统提示词、完整对话上下文与超时限制的输入对象。

        Returns:
            标记为 `QuerySource.MODEL` 的 `RecallQueryRecord`（`query` 可为 `None`）。

        Raises:
            Exception: 超时、模型调用失败或返回格式无效时抛出异常，由预检索服务降级兜底。
        """

    @abstractmethod
    async def request_selection_step(
        self, step_input: SelectionStepInput,
    ) -> SelectionStepResponse:
        """第二/三阶段：发送选材上下文与工具声明，取得模型本步推理与工具调用。

        Args:
            step_input: 包含完整消息历史、工具声明与可选超时限制的输入对象。

        Returns:
            包含 `assistant_text`、`reasoning_content` 与 `tool_calls` 的 `SelectionStepResponse`。
        """

    @abstractmethod
    async def generate_summary(
        self, summary_input: RecallSummaryInput,
    ) -> RecallSummaryResponse:
        """第四阶段：在安全超时内根据正式记忆材料生成交付回复模型的记忆总结。

        Args:
            summary_input: 包含总结系统提示词、材料载荷、可选安全超时及纠错轮次的消息列表。

        Returns:
            包含模型原始总结正文与 `finish_reason` 的 `RecallSummaryResponse`。
        """
