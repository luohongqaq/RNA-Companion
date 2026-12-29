"""定义长期记忆选材分支的工具执行上下文与工具产出模型。

公共步骤模型 `RecallStep`、`RecallToolExecution` 与 `ToolExecutionStatus`
已上提至 `features.recall.domain.execution`，此处仅保留长期记忆分支专用的工具上下文与产出结构。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any

from features.recall.domain.cursor import RecallCursorTable
from features.recall.domain.execution import RecallStep, RecallToolExecution, ToolExecutionStatus
from features.recall.domain.selection import SelectionReceipt
from .numbering import MemoryNumbering
from .selection import MemoryFinalSelection
from .tools import RecallPage


def _serialize_model_value(value: Any) -> Any:
    """递归将领域值对象转为 JSON 友好的紧凑结构，剔除字典中的 None 值。"""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {
            key: _serialize_model_value(item)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, (list, tuple)):
        return [_serialize_model_value(item) for item in value]
    return value


@dataclass(frozen=True, kw_only=True)
class MemoryToolContext:
    """单次工具执行所需的只读上下文。"""

    character_id: str
    snapshot_version: int
    numbering: MemoryNumbering
    cursor_table: RecallCursorTable = field(default_factory=RecallCursorTable)
    user_appellation: str = "对方"


@dataclass(frozen=True, kw_only=True)
class ToolExecutionOutcome:
    """单个工具调用执行完成后的完整产出。

    Attributes:
        tool_execution: 已填入状态与简略摘要的工具记录，用于持久化到 `recall_steps`。
        item_numbering: 分配或复用临时编号后的最新编号表。
        cursor_table: 签发新短游标后的最新短游标表。
        result_page: 查阅类工具返回给模型的分页结果。
        receipt: `finish_selection` 返回给模型的校验回执。
        final_selection: `finish_selection` 校验通过时生成的最终选材记录。
    """

    tool_execution: RecallToolExecution
    item_numbering: MemoryNumbering
    cursor_table: RecallCursorTable = field(default_factory=RecallCursorTable)
    result_page: RecallPage | None = None
    receipt: SelectionReceipt | None = None
    final_selection: MemoryFinalSelection | None = None

    def to_model_payload(self) -> dict[str, Any]:
        """将模型可见的工具结果序列化为紧凑 JSON 字典。

        Returns:
            不含 `None` 字段的 `RecallPage` 或 `SelectionReceipt` 字典。
        """
        target = self.receipt if self.receipt is not None else (self.result_page or RecallPage())
        return _serialize_model_value(asdict(target))
