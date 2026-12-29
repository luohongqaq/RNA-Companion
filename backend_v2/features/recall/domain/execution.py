"""定义在线召回各分支共用的模型步骤与工具调用执行轨迹模型。

由长期记忆分支与用户画像分支的选材服务、步骤持久化脚本及崩溃重放逻辑共用。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Generic, TypeVar

from .cursor import RecallCursorTable
from .selection import SelectionStepResponse

BranchProgress = TypeVar("BranchProgress")
Numbering = TypeVar("Numbering")
Selection = TypeVar("Selection")


class ToolExecutionStatus(StrEnum):
    """单次工具调用的轻量执行结果状态。"""

    OK = "ok"
    ERROR = "error"
    FALLBACK = "fallback"


@dataclass(frozen=True, kw_only=True)
class RecallToolExecution:
    """选材模型提出的单次工具调用及其轻量执行结果。

    当模型刚提出工具调用但尚未执行完时，`status` 为 None；
    执行完成后填入 `status` 和 `result_brief` 并回写步骤表。

    Attributes:
        tool_call_id: 模型返回的工具调用唯一标识。
        tool_name: 调用的工具名称。
        arguments: 解析后的工具调用参数字典。
        status: 工具执行状态；尚未执行完成时为 None。
        result_brief: 记录返回概览、兜底行为或报错原因的简短摘要。
    """

    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any]
    status: ToolExecutionStatus | None = None
    result_brief: str = ""

    def __post_init__(self) -> None:
        """校验调用标识和工具名非空。"""
        if not self.tool_call_id.strip() or not self.tool_name.strip():
            raise ValueError("工具调用标识和工具名称不能为空。")

    @staticmethod
    def parse_recorded_arguments(raw_arguments: str) -> dict[str, Any]:
        """将模型参数保存为可重放的对象，实际工具参数仍由工具定义校验。

        Args:
            raw_arguments: 模型返回的原始参数文本。

        Returns:
            解析出的字典。格式错误时用 _raw 保留原文，供失败记录排查。
        """
        try:
            parsed = json.loads(raw_arguments)
        except json.JSONDecodeError:
            return {"_raw": raw_arguments}
        return parsed if isinstance(parsed, dict) else {"_raw": raw_arguments}

    def with_result(
        self,
        *,
        status: ToolExecutionStatus,
        result_brief: str,
    ) -> RecallToolExecution:
        """返回填入执行状态与结果摘要后的新工具执行记录。

        Args:
            status: 本次工具执行状态。
            result_brief: 简略说明返回内容、兜底行为或报错原因。

        Returns:
            已附带执行结果的不可变记录。
        """
        return RecallToolExecution(
            tool_call_id=self.tool_call_id,
            tool_name=self.tool_name,
            arguments=dict(self.arguments),
            status=status,
            result_brief=result_brief,
        )

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的 JSON 字典。

        Returns:
            包含调用标识、工具名、参数、执行状态及结果摘要的字典。
        """
        return {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "arguments": dict(self.arguments),
            "status": self.status.value if self.status is not None else None,
            "result_brief": self.result_brief,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RecallToolExecution:
        """从持久化字典还原工具调用及执行结果。

        Args:
            payload: 数据库 JSON 反序列化后的字典。

        Returns:
            工具调用及执行结果对象。
        """
        raw_status = payload.get("status")
        return cls(
            tool_call_id=str(payload["tool_call_id"]),
            tool_name=str(payload["tool_name"]),
            arguments=dict(payload.get("arguments") or {}),
            status=ToolExecutionStatus(raw_status) if raw_status is not None else None,
            result_brief=str(payload.get("result_brief", "")),
        )


@dataclass(frozen=True, kw_only=True)
class RecallStep:
    """召回过程中的单一步骤，记录模型输出及本步全部工具调用与结果。

    step_index 从 1 起为选材循环每一步。崩溃恢复时检查最后一步中
    `status is None` 的执行项，直接重放或命中工具缓存。

    Attributes:
        step_index: 选材循环从 1 开始的步骤序号，读取已有记录时也接受 0。
        assistant_text: 模型在本步输出的可见文本内容。
        reasoning_content: 模型在本步输出的推理过程文本；无推理时为 None。
        tool_executions: 本步模型提出的工具调用及执行结果元组。
        created_at: 步骤记录创建 UTC 时间；未落库时为 None。
        submission_only: 是否已进入只能交卷的阶段，恢复后不能重新开放检索。
    """

    step_index: int
    assistant_text: str = ""
    reasoning_content: str | None = None
    tool_executions: tuple[RecallToolExecution, ...] = ()
    created_at: datetime | None = None
    submission_only: bool = False

    def __post_init__(self) -> None:
        """校验步骤序号非负。"""
        if self.step_index < 0:
            raise ValueError("步骤序号 step_index 不能为负数。")

    @classmethod
    def from_response(
        cls, step_index: int, response: SelectionStepResponse, *,
        executions: tuple[RecallToolExecution, ...] | None = None,
        submission_only: bool = False,
    ) -> RecallStep:
        """记录模型响应，查阅工具执行前先保存待执行清单。

        Args:
            step_index: 当前选材步骤序号。
            response: 本步模型响应。
            executions: 已知的执行结果，省略时按调用顺序创建待执行记录。
            submission_only: 是否只允许提交选材结果。

        Returns:
            可用于中断恢复的步骤快照。
        """
        if executions is None:
            executions = tuple(
                RecallToolExecution(
                    tool_call_id=call.id,
                    tool_name=call.name,
                    arguments=RecallToolExecution.parse_recorded_arguments(call.arguments),
                )
                for call in response.tool_calls
            )
        return cls(
            step_index=step_index,
            assistant_text=response.assistant_text,
            reasoning_content=response.reasoning_content,
            tool_executions=executions,
            submission_only=submission_only,
        )

    def with_executions(self, executions: tuple[RecallToolExecution, ...]) -> RecallStep:
        """保留原始响应和步骤序号，仅更新本步的工具执行记录。

        Args:
            executions: 按原调用顺序排列的执行结果。

        Returns:
            更新后的步骤快照。
        """
        return replace(self, tool_executions=executions)

    def counts_as_submission(self, finish_tool_name: str = "finish_selection") -> bool:
        """判断本步是否占用一次交卷机会。

        探索时只有单独调用交卷工具才计数；强制交卷阶段即使模型漏调或混调工具也计数。

        Args:
            finish_tool_name: 当前分支对应的交卷工具名称。

        Returns:
            本步是否计入交卷尝试次数。
        """
        if self.submission_only:
            return True
        return (
            len(self.tool_executions) == 1
            and self.tool_executions[0].tool_name == finish_tool_name
        )

    def pending_tool_executions(self) -> tuple[RecallToolExecution, ...]:
        """返回本步中尚未落库执行结果的工具调用列表。

        Returns:
            `status` 仍为 None 的工具执行记录元组，保持原提出顺序。
        """
        return tuple(
            execution
            for execution in self.tool_executions
            if execution.status is None
        )


@dataclass(frozen=True, kw_only=True)
class StepToolResult(Generic[Numbering, Selection]):
    """一次模型响应中所有工具调用的处理结果。

    executions 按模型提出的顺序保存每个调用的记录，可能只有一条。
    编号表与游标供下一步继续查阅，交卷通过时 final_selection 才有值。
    """

    executions: tuple[RecallToolExecution, ...]
    numbering: Numbering
    cursor_table: RecallCursorTable
    final_selection: Selection | None
    cutoff_during_tools: bool
    submission_rejections: int


@dataclass(frozen=True, kw_only=True)
class SelectionLoopResult(Generic[BranchProgress]):
    """选材阶段的交接结果，编号表、游标和已选材料都从分支进度读取。

    下一步序号用于继续追加步骤。探索时被拒绝的交卷会占用强制交卷的纠错机会，
    恢复时由探索循环根据已保存步骤重新计算。
    """

    progress: BranchProgress
    next_step_index: int
    submission_rejections: int = 0


__all__ = [
    "SelectionLoopResult",
    "StepToolResult",
    "RecallStep",
    "RecallToolExecution",
    "ToolExecutionStatus",
]
