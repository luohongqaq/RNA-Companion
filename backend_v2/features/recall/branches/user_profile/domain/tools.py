"""定义画像选材的两个工具及其模型可见的栏目、条目和回执参数。

栏目名称与记忆契约保持一致。模型只看本轮编号，不接触画像主键。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from features.recall.domain.selection import SelectionReason


class UserProfileRecallTool(StrEnum):
    """用户画像选材 Agent 可调用的两个工具。"""

    READ_USER_PROFILE_CATEGORY = "read_user_profile_category"
    FINISH_USER_PROFILE_SELECTION = "finish_user_profile_selection"


class RecallUserProfileCategory(StrEnum):
    """用户画像选材工具协议使用的 7 大固定栏目枚举，取值与记忆模块公开分类一一对应。"""

    IDENTITY_BACKGROUND = "identity_background"
    INTERESTS_TASTES = "interests_tastes"
    COMMUNICATION_STYLE = "communication_style"
    PERSONALITY_VALUES = "personality_values"
    HABITS_ROUTINES = "habits_routines"
    EMOTIONS_BOUNDARIES = "emotions_boundaries"
    LONG_TERM_ASPIRATIONS = "long_term_aspirations"


@dataclass(frozen=True, kw_only=True)
class ReadUserProfileCategoryArguments:
    """按 7 大固定栏目之一读取当前快照下有效用户画像的工具参数。

    Attributes:
        category: 目标用户画像栏目枚举。
        reason: 本次读取或翻页的简短目的说明。
        cursor: 续读下一页时原样传回的短游标；首页查询时为 None。
    """

    category: RecallUserProfileCategory
    reason: str
    cursor: str | None = None

    def __post_init__(self) -> None:
        """拒绝空白查阅理由与空白游标。"""
        if not self.reason.strip():
            raise ValueError("查阅理由 reason 不能为空白")
        if self.cursor is not None and not self.cursor.strip():
            raise ValueError("已填写的游标 cursor 不能为空白")


@dataclass(frozen=True, kw_only=True)
class SelectedUserProfile:
    """用本分支临时正整数编号提交的单条用户画像。

    Attributes:
        id: 本分支已展示过的正整数用户画像编号。
        reason: 本轮回复需要参考该条用户画像的具体理由。
    """

    id: int
    reason: str

    def __post_init__(self) -> None:
        """校验编号为正整数且选材理由非空。"""
        if self.id <= 0 or not self.reason.strip():
            raise ValueError("选中用户画像需要正整数编号和具体理由")


@dataclass(frozen=True, kw_only=True)
class FinishUserProfileSelectionArguments:
    """提交本轮选中的用户画像编号清单与交接提示。

    Attributes:
        reason_code: 结束本轮用户画像选材的业务原因枚举。
        selected: 按重要程度排列的终选用户画像列表（上限由配置控制，默认 8 条）。
        unresolved: 尚未核实完毕的缺口说明元组。
        selection_summary: 本轮相关画像的整体判断，供总结时核实。
        next_turn_hint: 可选的留给下轮用户画像选材参考的交接提示。
    """

    reason_code: SelectionReason
    selected: tuple[SelectedUserProfile, ...]
    unresolved: tuple[str, ...] = ()
    next_turn_hint: str = ""
    selection_summary: str = ""

    def __post_init__(self) -> None:
        """检查编号去重以及结束原因与选材/未决缺口的一致性。"""
        if len({item.id for item in self.selected}) != len(self.selected):
            raise ValueError("同一用户画像编号不能重复提交")
        if any(not issue.strip() for issue in self.unresolved):
            raise ValueError("未决问题不能为空白")
        match self.reason_code:
            case SelectionReason.NO_MEMORY_NEEDED | SelectionReason.NO_RELEVANT_MEMORY:
                if self.selected or self.unresolved:
                    raise ValueError("正常空选时 selected 和 unresolved 都应为空")
            case SelectionReason.SELECTED:
                if not self.selected:
                    raise ValueError("selected 至少需要一项用户画像")
            case SelectionReason.INCOMPLETE:
                if not self.unresolved:
                    raise ValueError("incomplete 需要说明尚未核实的缺口")


@dataclass(frozen=True, kw_only=True)
class UserProfileCategorySummary:
    """大目录首屏展示的单个用户画像栏目概览项。

    Attributes:
        category: 7 大固定栏目枚举。
        label: 栏目中文名。
        count: 当前快照下该栏目的有效用户画像条数。
    """

    category: RecallUserProfileCategory
    label: str
    count: int

    def to_payload(self) -> dict[str, Any]:
        """转换为模型首屏可读字典。"""
        return {
            "category": self.category.value,
            "label": self.label,
            "count": self.count,
        }


@dataclass(frozen=True, kw_only=True)
class UserProfileDisplayItem:
    """展示给用户画像选材模型的单条有效用户画像（不含内部主键与原话证据）。

    Attributes:
        id: 本分支分配的正整数临时编号。
        category: 所属 7 大固定栏目枚举。
        category_label: 栏目中文名。
        name: 简短用户画像标题。
        statement: 一句话原子结论。
        usage_scenarios: 适用场景列表。
    """

    id: int
    category: RecallUserProfileCategory
    category_label: str
    name: str
    statement: str
    usage_scenarios: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        """转换为模型工具返回或首屏目录 JSON 字典。"""
        payload: dict[str, Any] = {
            "id": self.id,
            "category": self.category.value,
            "category_label": self.category_label,
            "name": self.name,
            "statement": self.statement,
        }
        if self.usage_scenarios:
            payload["usage_scenarios"] = list(self.usage_scenarios)
        return payload


@dataclass(frozen=True, kw_only=True)
class UserProfileCategoryPage:
    """`read_user_profile_category` 单次按栏目分页读取的结果结构。

    Attributes:
        category: 查询的目标栏目。
        category_label: 目标栏目的中文名。
        items: 本页已编号的有效用户画像列表。
        next_cursor: 仍有下一页时供模型原样传回的短游标；已到末尾时为 None。
        has_more: 是否还有未展示的下一页记录。
        errors: 参数或游标校验失败时的错误列表。
    """

    category: RecallUserProfileCategory
    category_label: str
    items: tuple[UserProfileDisplayItem, ...] = ()
    next_cursor: str | None = None
    has_more: bool = False
    errors: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        """序列化为回传给模型的工具结果字典。"""
        payload: dict[str, Any] = {
            "category": self.category.value,
            "category_label": self.category_label,
            "items": [item.to_payload() for item in self.items],
            "has_more": self.has_more,
        }
        if self.next_cursor is not None:
            payload["next_cursor"] = self.next_cursor
        if self.errors:
            payload["errors"] = list(self.errors)
        return payload
