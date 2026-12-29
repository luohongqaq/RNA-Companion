"""定义单角色用户画像的公开分类枚举、只读视图与按栏目分页结构。

所有公开类型统一以 `UserProfile` 为前缀，与日记中的 `DailyProfileFactView` 区分。
在线召回仅暴露当前有效的最新用户画像（不含内部证据原话与来源回合），按 7 大固定栏目
浏览与读取详情。
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class UserProfileCategory(StrEnum):
    """单角色用户画像的 7 大固定互斥分类。"""

    IDENTITY_BACKGROUND = "identity_background"
    INTERESTS_TASTES = "interests_tastes"
    COMMUNICATION_STYLE = "communication_style"
    PERSONALITY_VALUES = "personality_values"
    HABITS_ROUTINES = "habits_routines"
    EMOTIONS_BOUNDARIES = "emotions_boundaries"
    LONG_TERM_ASPIRATIONS = "long_term_aspirations"

    def label(self) -> str:
        """返回面向目录展示与提示词的中文分类名。"""
        return _CATEGORY_LABELS[self]


_CATEGORY_LABELS: dict[UserProfileCategory, str] = {
    UserProfileCategory.IDENTITY_BACKGROUND: "身份与长期背景",
    UserProfileCategory.INTERESTS_TASTES: "兴趣喜好与审美",
    UserProfileCategory.COMMUNICATION_STYLE: "沟通与相处偏好",
    UserProfileCategory.PERSONALITY_VALUES: "性格特质与价值观",
    UserProfileCategory.HABITS_ROUTINES: "作息与行为习惯",
    UserProfileCategory.EMOTIONS_BOUNDARIES: "情绪触发点与边界",
    UserProfileCategory.LONG_TERM_ASPIRATIONS: "长期愿景与方向",
}


class UserProfileStatus(StrEnum):
    """用户画像条目的生命周期状态。"""

    ACTIVE = "active"
    ARCHIVED = "archived"


class UserProfileOperation(StrEnum):
    """审核汇总阶段对用户画像条目执行的显式变更操作。"""

    ADD = "add"
    REVISE = "revise"
    ARCHIVE = "archive"
    MERGE = "merge"


@dataclass(frozen=True)
class UserProfileContent:
    """对外公开的单条用户画像正文内容（不含内部证据原话）。

    Attributes:
        category: 所属 7 大固定分类枚举。
        name: 简短画像标题，便于目录快速定位。
        statement: 一句话原子结论。
        rationale: 原因或适用背景（沟通偏好与边界类重点填写）；无时为 None。
        usage_scenarios: 未来哪些对话场景下会用到该画像（1–3 条）。
        status: 本版记录对应的生命周期状态。
        operation: 产生本版的变更操作枚举。
        change_reason: 本次新增或变更的原因说明；无时为 None。
    """

    category: UserProfileCategory
    name: str
    statement: str
    rationale: str | None = None
    usage_scenarios: tuple[str, ...] = ()
    status: UserProfileStatus = UserProfileStatus.ACTIVE
    operation: UserProfileOperation = UserProfileOperation.ADD
    change_reason: str | None = None

    def render_directory_line(self) -> str:
        """渲染面向画像按栏目浏览的精简单行摘要。

        Returns:
            包含分类中文名、标题、一句话结论与适用场景的单行文本。
        """
        scenarios = f"（适用：{'；'.join(self.usage_scenarios)}）" if self.usage_scenarios else ""
        return f"[{self.category.label()}] {self.name}：{self.statement}{scenarios}"

    def render(self) -> str:
        """渲染用户画像的完整公开正文，供在线召回与总结阶段阅读。

        Returns:
            包含分类、标题、结论、背景原因与适用场景的纯文本。
        """
        lines = [
            f"用户画像：{self.name}（分类：{self.category.label()}）",
            f"结论：{self.statement}",
        ]
        if self.rationale:
            lines.append(f"原因与背景：{self.rationale}")
        if self.usage_scenarios:
            lines.append(f"适用场景：{'；'.join(self.usage_scenarios)}")
        return "\n".join(lines)


@dataclass(frozen=True)
class UserProfileListItem:
    """按栏目浏览固定快照时返回的单条有效用户画像摘要。

    Attributes:
        document_id: 画像唯一标识（`fact_id`）。
        category: 所属 7 大固定分类枚举。
        name: 简短画像标题。
        statement: 一句话原子结论。
        usage_scenarios: 适用场景列表。
        status: 当前状态（固定快照目录仅返回 `active`）。
        revision: 该快照版本中锁定的正文版本号。
        acquired_at: 得知时间，取支撑该画像的来源回合中最晚的发生时间（UTC）。
        updated_at: 该画像版本最后一次写入快照的时间（UTC）。
    """

    document_id: str
    category: UserProfileCategory
    name: str
    statement: str
    usage_scenarios: tuple[str, ...]
    status: UserProfileStatus
    revision: int
    acquired_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class UserProfileListRequest:
    """查询指定角色在固定快照下的画像目录，续页沿用原栏目。"""

    character_id: str
    snapshot_version: int
    limit: int = 20
    cursor: str | None = None
    category: UserProfileCategory | None = None


@dataclass(frozen=True)
class UserProfilePage:
    """按栏目分页浏览用户画像目录的结果。

    Attributes:
        items: 本页有效用户画像摘要元组。
        next_cursor: 下一页分页游标；无更多记录时为 None。
    """

    items: tuple[UserProfileListItem, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class UserProfileDetail:
    """固定目录快照中单条用户画像的完整公开详情。

    Attributes:
        document_id: 画像唯一标识（`fact_id`）。
        character_id: 所属角色标识（单角色专属）。
        category: 所属 7 大固定分类枚举。
        name: 简短画像标题。
        status: 当前状态。
        revision: 锁定的正文版本号。
        acquired_at: 得知时间，取支撑该画像的来源回合中最晚的发生时间（UTC）。
        updated_at: 该画像版本最后一次写入快照的时间（UTC）。
        document: 完整公开正文内容。
    """

    document_id: str
    character_id: str
    category: UserProfileCategory
    name: str
    status: UserProfileStatus
    revision: int
    acquired_at: datetime
    updated_at: datetime
    document: UserProfileContent
