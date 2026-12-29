"""保存用户画像交卷结果，按本轮编号还原正式画像引用。

合并总结阶段使用这些引用读取固定快照，不把临时编号当作数据库主键。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from features.recall.domain.cursor import RecallCursorTable
from features.recall.domain.selection import RecallReason
from .numbering import UserProfileNumbering
from .tools import SelectedUserProfile, UserProfileCategorySummary, UserProfileDisplayItem


@dataclass(frozen=True, kw_only=True)
class UserProfileInitialScreen:
    """小目录展示已编号的条目，大目录只展示栏目数量。"""

    numbering: UserProfileNumbering
    items: tuple[UserProfileDisplayItem, ...] = ()
    categories: tuple[UserProfileCategorySummary, ...] = ()


@dataclass(frozen=True, kw_only=True)
class UserProfileFinalSelection:
    """用户画像选材分支结束时固化的最终选材记录。

    Attributes:
        reason: 召回结束的业务原因枚举。
        selected: 最终选中的用户画像编号及理由列表。
        unresolved: 尚未核实完毕的缺口说明元组。
        selection_summary: 交给本轮总结模型核对的画像判断。
        next_turn_hint: 留给后续回合用户画像选材参考的交接提示。
    """

    reason: RecallReason
    selected: tuple[SelectedUserProfile, ...] = ()
    unresolved: tuple[str, ...] = ()
    next_turn_hint: str = ""
    selection_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的 JSON 字典。"""
        return {
            "reason": self.reason.value,
            "selected": [
                {"id": item.id, "reason": item.reason}
                for item in self.selected
            ],
            "unresolved": list(self.unresolved),
            "next_turn_hint": self.next_turn_hint,
            "selection_summary": self.selection_summary,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> UserProfileFinalSelection:
        """从持久化字典还原用户画像终选记录。"""
        selected = tuple(
            SelectedUserProfile(id=int(item["id"]), reason=str(item["reason"]))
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
class UserProfileSelectionOutcome:
    """用户画像选材循环结束后的完整产出，供合并总结阶段还原完整用户画像正文。

    Attributes:
        final_selection: 通过校验或超时降级兜底的用户画像终选记录。
        numbering: 本分支全部已展示用户画像的独立编号表。
        cursor_table: 本分支签发与解析短游标后的最新游标表。
        step_count: 本次用户画像选材实际执行的模型调用步数。
    """

    final_selection: UserProfileFinalSelection
    numbering: UserProfileNumbering
    cursor_table: RecallCursorTable
    step_count: int

    def selected_fact_refs(self) -> tuple[tuple[str, int], ...]:
        """按终选顺序将临时编号还原为 `(fact_id, revision)` 元组。

        Returns:
            供后续总结阶段通过 `get_snapshot_user_profile` 拉取完整公开详情的引用序列。
        """
        refs: list[tuple[str, int]] = []
        for selected_item in self.final_selection.selected:
            resolved = self.numbering.resolve(selected_item.id)
            if resolved is not None:
                refs.append((resolved.fact_id, resolved.revision))
        return tuple(refs)
