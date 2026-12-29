"""定义选材 Agent 多步探索循环、最终选材提交与强制交卷阶段的领域模型。

由 `RecallWriter`、`LlmRecallWriter`、`MemorySelectionService` 及工具执行器共用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from features.recall.domain.cursor import RecallCursorTable
from .numbering import MemoryNumbering
from .tools import SelectedMemory, SelectionKind
from features.recall.domain.selection import RecallReason


@dataclass(frozen=True, kw_only=True)
class MemoryFinalSelection:
    """召回结束时固化的最终选材记录与跨回合交接笔记。

    `next_turn_hint` 专门写给后续回合的召回模型参考（例如记录已排雷方向或
    `incomplete` 超时前的搜索经验），不会注入给回复模型。

    Attributes:
        reason: 召回结束的业务原因枚举。
        selected: 最终选中并交付汇总的材料引用列表。
        unresolved: 尚未核实完毕的缺口说明元组。
        selection_summary: 交给本轮总结模型核对的历史联系。
        next_turn_hint: 留给后续回合召回模型参考的搜索交接提示。
    """

    reason: RecallReason
    selected: tuple[SelectedMemory, ...] = ()
    unresolved: tuple[str, ...] = ()
    next_turn_hint: str = ""
    selection_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的 JSON 字典。

        Returns:
            包含结束原因、选中材料清单、未决缺口及下轮提示的字典。
        """
        return {
            "reason": self.reason.value,
            "selected": [
                {
                    "kind": item.kind.value,
                    "id": item.id,
                    "reason": item.reason,
                    "include_daily": item.include_daily,
                }
                for item in self.selected
            ],
            "unresolved": list(self.unresolved),
            "next_turn_hint": self.next_turn_hint,
            "selection_summary": self.selection_summary,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> MemoryFinalSelection:
        """从持久化字典还原最终选材记录。

        Args:
            payload: 数据库 JSON 反序列化后的字典。

        Returns:
            最终选材记录对象。
        """
        selected = tuple(
            SelectedMemory(
                kind=SelectionKind(item["kind"]),
                id=int(item["id"]),
                reason=str(item["reason"]),
                include_daily=item.get("include_daily"),
            )
            for item in (payload.get("selected") or ())
        )
        return cls(
            reason=RecallReason(payload["reason"]),
            selected=selected,
            unresolved=tuple(str(text) for text in (payload.get("unresolved") or ())),
            next_turn_hint=str(payload.get("next_turn_hint", "")),
            selection_summary=str(payload.get("selection_summary", "")),
        )


@dataclass(frozen=True, kw_only=True)
class MemorySelectionOutcome:
    """选材循环结束后交付给正式取材与总结阶段的最终产出。

    Attributes:
        final_selection: 通过校验（或超时降级兜底）的最终选材记录与 `next_turn_hint`。
        numbering: 本轮全部已展示材料的最终编号表，供总结阶段反查正式记忆文档。
        cursor_table: 本轮最终短游标表。
        step_count: 本次选材实际执行的步骤总数。
    """

    final_selection: MemoryFinalSelection
    numbering: MemoryNumbering
    cursor_table: RecallCursorTable
    step_count: int
