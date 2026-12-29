"""定义在线记忆召回正式正文装填、自动附带日记与独立总结阶段的领域模型。

由 `RecallSummaryService`、`RecallSummaryInputProcessor`、`RecallWriter` 与
`LlmRecallWriter` 共用，负责承载已按固定快照装填好的记忆材料、总结模型请求与响应以及最终产出。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date

from contracts.recall import RecallStatus
from shared.llm import LlmMessage

from ..branches.memory.domain.selection import MemorySelectionOutcome
from ..branches.memory.domain.tools import SelectionKind
from ..branches.user_profile.domain.selection import UserProfileSelectionOutcome
from .selection import RecallReason


@dataclass(frozen=True, kw_only=True)
class RecallSelections:
    """汇总两路选材结果，分支未启用或未能按时交卷时没有对应结果。

    Attributes:
        memory: 记忆分支的终选清单及其编号表。
        user_profile: 画像分支的终选清单及其编号表。
        timed_out: 选材是否耗尽总预算，决定还能否开始总结。
    """

    memory: MemorySelectionOutcome | None
    user_profile: UserProfileSelectionOutcome | None
    timed_out: bool = False

    def completion_reason(self, status: RecallStatus) -> RecallReason:
        """按交付状态确定结束原因，空结果保留记忆分支的原始判断。"""
        if status is RecallStatus.READY:
            return RecallReason.SELECTED
        if status is RecallStatus.EMPTY and self.memory is not None:
            return self.memory.final_selection.reason
        return RecallReason.INCOMPLETE


_SELECTION_KIND_LABELS: dict[SelectionKind, str] = {
    SelectionKind.DAILY: "日记",
    SelectionKind.EVENT: "独立事件",
    SelectionKind.TOPIC_DAY: "主题日块",
    SelectionKind.TOPIC_OVERVIEW: "主题概览",
}


@dataclass(frozen=True, kw_only=True)
class MaterializedRecallItem:
    """按固定快照装填完成的单份正式记忆材料。

    Attributes:
        kind: 对应的记忆材料类型。
        document_id: 正式记忆文档标识（日记、独立事件卡或主题 ID）。
        title: 记忆文档标题。
        acquire_date: 日记日期或事件/主题日块的获知日期；主题概览时为 None。
        rendered_text: 剔除内部来源与证据原话后的正式 Markdown 正文。
        selection_reason: 选材 Agent 给出的选择依据；自动附带日记时为附带来源说明。
        attached_auto_daily: 是否为根据事件或主题日块获知日自动附带的对应日记。
        token_count: 本份已渲染正文的估算 Token 数。
    """

    kind: SelectionKind
    document_id: str
    title: str
    acquire_date: date | None = None
    rendered_text: str
    selection_reason: str = ""
    attached_auto_daily: bool = False
    token_count: int = 0

    def render_section(self) -> str:
        """将单份正式材料格式化为供总结模型阅读的文本段落。

        Returns:
            包含材料类型标头、可选选材说明与正式正文的文本块。
        """
        kind_label = "对应日记（自动附带）" if self.attached_auto_daily else _SELECTION_KIND_LABELS[self.kind]
        date_suffix = f"｜{self.acquire_date.isoformat()}" if self.acquire_date is not None else ""
        header = f"【{kind_label}{date_suffix}】{self.title}"
        lines = [header]
        if self.selection_reason.strip():
            lines.append(f"选材说明：{self.selection_reason.strip()}")
        lines.append(self.rendered_text.strip())
        return "\n".join(lines)


@dataclass(frozen=True, kw_only=True)
class MaterializedUserProfileItem:
    """按固定快照装填完成的单条长期用户画像公开正文。

    Attributes:
        fact_id: 正式用户画像标识。
        category_label: 所属 7 大固定栏目的中文名。
        name: 简短用户画像标题。
        rendered_text: 剔除内部原话证据后的公开画像正文。
        selection_reason: 画像选材分支给出的本轮选择理由。
        token_count: 本条已渲染正文的估算 Token 数。
    """

    fact_id: str
    category_label: str
    name: str
    rendered_text: str
    selection_reason: str = ""
    token_count: int = 0

    def render_section(self) -> str:
        """将单条用户画像格式化为供总结模型阅读的文本段落。"""
        header = f"【用户画像｜{self.category_label}】{self.name}"
        lines = [header]
        if self.selection_reason.strip():
            lines.append(f"选材说明：{self.selection_reason.strip()}")
        lines.append(self.rendered_text.strip())
        return "\n".join(lines)


@dataclass(frozen=True, kw_only=True)
class RecallMaterialBundle:
    """按固定快照完成正文装填、日记去重与预算裁剪后的完整材料包。

    Attributes:
        items: 最终纳入总结输入的长期记忆正式材料元组（先显式选材，后自动附带日记）。
        user_profiles: 最终纳入总结输入的长期用户画像元组。
        attached_daily_dates: 本次实际自动附带的日记日期元组。
        skipped_daily_dates: 因无当日日记、超篇数上限或超总预算而跳过的附带日记日期元组。
        total_tokens: 所有纳入材料合计占用的 Token 数。
    """

    items: tuple[MaterializedRecallItem, ...] = ()
    user_profiles: tuple[MaterializedUserProfileItem, ...] = ()
    attached_daily_dates: tuple[date, ...] = ()
    skipped_daily_dates: tuple[date, ...] = ()
    total_tokens: int = 0

    def has_any_materials(self) -> bool:
        """返回长期记忆或用户画像中是否至少装填出一条有效材料。"""
        return bool(self.items or self.user_profiles)

    def render_memories_text(self) -> str:
        """按顺序拼装全部正式材料，生成提交给总结模型的 `MEMORIES` 正文。

        Returns:
            以分隔线连接的多份正式材料正文；无材料时返回空字符串。
        """
        return "\n\n---\n\n".join(item.render_section() for item in self.items)

    def render_user_profiles_text(self) -> str:
        """按顺序拼装全部长期用户画像，生成提交给总结模型的 `USER_PROFILES` 正文。

        Returns:
            以分隔线连接的多条用户画像正文；无画像时返回空字符串。
        """
        return "\n\n---\n\n".join(item.render_section() for item in self.user_profiles)


@dataclass(frozen=True, kw_only=True)
class RecallSummaryInput:
    """发送给独立总结模型的完整消息列表与防挂死安全超时。

    Attributes:
        messages: 按对话顺序排列的消息元组（首轮为 system + user，纠错重试时追加 assistant + user）。
        timeout_seconds: 可选的单次请求安全超时上限（秒）；None 表示不设上限。
    """

    messages: tuple[LlmMessage, ...]
    timeout_seconds: float | None = None


@dataclass(frozen=True, kw_only=True)
class RecallSummaryResponse:
    """独立总结模型单次调用返回的结构化响应。

    Attributes:
        content: 模型输出的总结正文文本。
        finish_reason: 厂商返回的结束原因标记。
    """

    content: str = ""
    finish_reason: str | None = None


@dataclass(frozen=True, kw_only=True)
class RecallSummaryOutcome:
    """独立总结阶段完成后的最终产出，供上层编排写入召回结果并交付回复模块。

    Attributes:
        status: 交付给回复侧的召回状态（`READY`、`EMPTY` 或 `INCOMPLETE`）。
        summary: 可用记忆总结正文；仅 `READY` 状态非空。
        material_bundle: 本次装填的正式材料包；空选跳过总结时为 None。
        retry_count: 因输出不合规触发的纠错重试次数。
        error_message: 降级原因，仅供诊断，即使整体判断可交付也保留。
        error_type: 异常分类，供召回记录按原因统计。
        delivered_branches: 降级时实际采用的分支判断数量，正常总结为零。
    """

    status: RecallStatus
    summary: str = ""
    material_bundle: RecallMaterialBundle | None = None
    retry_count: int = 0
    error_message: str | None = None
    error_type: str | None = None
    delivered_branches: int = 0

    def __post_init__(self) -> None:
        """校验状态与总结正文的一致性，防止未完成结果泄漏到回复侧。"""
        if self.status is RecallStatus.READY and not self.summary.strip():
            raise ValueError("READY 状态的总结结果必须包含非空正文。")
        if self.status is not RecallStatus.READY and self.summary:
            raise ValueError("EMPTY 或 INCOMPLETE 状态不能携带总结正文。")

    def with_selection_summaries(self, selections: RecallSelections, *, max_chars: int) -> RecallSummaryOutcome:
        """总结失败时使用已交卷分支的完整判断，保留原始诊断信息。

        Args:
            selections: 截止前完成的分支结果。
            max_chars: 判断和缺口共用的交付字符上限。

        Returns:
            有材料可交付时返回 READY，否则保留原失败结果。
        """
        judgments = []
        gaps = []
        for branch in (selections.memory, selections.user_profile):
            if branch is None or not branch.final_selection.selected:
                continue
            selection = branch.final_selection
            judgment = selection.selection_summary.strip()
            if not judgment or judgment in judgments:
                continue
            # 不截断一句判断，以免丢掉否定词。只有采用判断后才能附带它的缺口。
            if len("\n".join([*judgments, judgment])) <= max_chars:
                judgments.append(judgment)
                gaps.extend(selection.unresolved)
        if not judgments:
            return self
        result = replace(
            self, status=RecallStatus.READY, summary="\n".join(judgments),
            delivered_branches=len(judgments),
        )
        return result.with_unresolved(tuple(gaps), max_chars=max_chars)

    def with_unresolved(self, unresolved: tuple[str, ...], *, max_chars: int) -> RecallSummaryOutcome:
        """在可用总结后附上选材时尚未确认的细节。

        Args:
            unresolved: 选材模型提交的缺口，按记忆、画像的顺序排列。
            max_chars: 包括标题和换行在内的交付正文总字符上限。

        Returns:
            附带完整缺口的结果。没有可交付的内容时返回原对象。
        """
        if self.status is not RecallStatus.READY or not unresolved:
            return self

        # 保留总结全文。缺口按原顺序去重，整条放不下就跳过，避免截掉否定或限定条件。
        heading = "\n\n## 我还不能确认的细节"
        remaining = max_chars - len(self.summary) - len(heading)
        lines = []
        for detail in dict.fromkeys(text.strip() for text in unresolved):
            line = f"\n- {detail}"
            if detail and len(line) <= remaining:
                lines.append(line)
                remaining -= len(line)
        if not lines:
            return self
        return replace(self, summary=self.summary + heading + "".join(lines))
