"""负责选材 Agent 多轮对话消息构造、运行时预算更新与错误反馈组装。

由 `MemorySelectionService` 和 `SelectionHistoryReplayer` 共用，集中维护模型
可见的消息格式，避免主探索循环被 JSON 拼装和混批拒绝细节淹没。
"""

from __future__ import annotations

import json
from typing import Any

from shared.llm import LlmMessage, LlmToolCall

from features.recall.config import RecallConfig
from features.recall.selection.messages import SelectionBudget
from ..domain.execution import RecallToolExecution, ToolExecutionStatus
from ..domain.preparation import MemorySelectionInput
from ..domain.selection import MemoryFinalSelection
from features.recall.domain.selection import RecallReason
from ..domain.tools import MemoryRecallTool


class SelectionMessageBuilder:
    """组织选材模型的多轮对话消息、预算提示与工具反馈载荷。"""

    SUBMISSION_REMINDER = "强制交卷阶段必须且只能单独调用 finish_selection。"
    EXPLORATION_REMINDER = "请不要直接回复正文。如需查阅记忆请调用检索工具，证据足够或无需记忆请调用 finish_selection。"

    def __init__(self, config: RecallConfig) -> None:
        """绑定选材预算与交卷限额配置。

        Args:
            config: 包含页预算与终选限额的在线召回配置。
        """
        self._config = config

    @staticmethod
    def build_initial_messages(selection_input: MemorySelectionInput) -> list[LlmMessage]:
        """按首轮准备产出构造 `system + initial user` 初始消息列表。

        Args:
            selection_input: 预检索阶段产出的系统提示词与初始结构化载荷。

        Returns:
            可直接追加探索步骤的可变消息列表。
        """
        return [
            LlmMessage("system", selection_input.system_prompt),
            LlmMessage(
                "user",
                json.dumps(selection_input.initial_payload, ensure_ascii=False, separators=(",", ":")),
            ),
        ]

    def with_runtime_budget_message(
        self,
        messages: list[LlmMessage],
        *,
        remaining_seconds: float,
        submission_only: bool,
    ) -> tuple[LlmMessage, ...]:
        """在当前消息历史副本末尾附带实时剩余搜索时间与阶段提示。

        Args:
            messages: 已累积的多轮消息列表（不原地修改）。
            remaining_seconds: 距离搜索截止时间的剩余秒数。
            submission_only: 是否已进入仅允许 `finish_selection` 的强制交卷阶段。

        Returns:
            附带最新预算信息的不可变消息元组。
        """
        return SelectionBudget.append_to(
            messages, remaining_seconds=remaining_seconds, submission_only=submission_only,
            max_items=self._config.finish_selection_max_items,
            reminder=(
                "本轮搜索时间已到，现已进入强制交卷阶段，只能调用 finish_selection。"
                "请立即用已经核验的材料提交；若仍有必要缺口，请使用 incomplete 并在 next_turn_hint 留下经验供下一轮参考。"
            ),
        )

    @staticmethod
    def reject_mixed_batch(
        tool_calls: tuple[LlmToolCall, ...],
        messages: list[LlmMessage],
        *,
        error_text: str = "finish_selection 必须单独调用，不能与其他检索工具混在同一批请求中。",
    ) -> tuple[RecallToolExecution, ...]:
        """拒绝将 `finish_selection` 与其他查阅工具混批的调用，并逐条回填 `tool` 错误消息。

        Args:
            tool_calls: 本步模型提出的混批工具调用。
            messages: 累积消息列表（原地追加成对 `tool` 消息）。
            error_text: 告知模型本批调用被拒绝的原因。

        Returns:
            全部标记为 `ERROR` 的工具执行记录元组。
        """
        executions: list[RecallToolExecution] = []
        for call in tool_calls:
            executions.append(RecallToolExecution(
                tool_call_id=call.id,
                tool_name=call.name,
                arguments=RecallToolExecution.parse_recorded_arguments(call.arguments),
                status=ToolExecutionStatus.ERROR,
                result_brief=error_text,
            ))
            messages.append(LlmMessage(
                role="tool",
                content=json.dumps({"errors": [error_text]}, ensure_ascii=False),
                tool_call_id=call.id,
            ))
        return tuple(executions)

    @staticmethod
    def build_saved_error_payload(execution: RecallToolExecution) -> dict[str, Any]:
        """将历史上已明确失败或被拒绝的工具执行记录还原为模型可见的错误反馈载荷。

        Args:
            execution: 数据库中已保存为 `ERROR` 状态的工具执行记录。

        Returns:
            与原运行路径结构一致的错误字典（交卷工具带 `accepted=False`）。
        """
        message = execution.result_brief or "该工具调用在历史执行中未通过校验。"
        if execution.tool_name == MemoryRecallTool.FINISH_SELECTION.value:
            return {"accepted": False, "errors": [message]}
        return {"errors": [message]}

    @staticmethod
    def build_incomplete_fallback(reason_detail: str) -> MemoryFinalSelection:
        """构造强制交卷失败时的兜底 `INCOMPLETE` 选材记录。

        Args:
            reason_detail: 导致未完成的具体原因。

        Returns:
            不阻断回复流程的 `INCOMPLETE` 选材记录。
        """
        return MemoryFinalSelection(
            reason=RecallReason.INCOMPLETE,
            selected=(),
            unresolved=(reason_detail,),
            next_turn_hint=f"上一轮未能完成交卷（{reason_detail}），下轮可换用更精确的检索条件。",
        )
