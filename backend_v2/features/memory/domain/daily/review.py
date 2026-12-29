"""定义日记审核意见和局部修改结果。

解析器把模型给出的回合号还原成真实标识。审核意见即使缺少可靠引用也可以保留，
正文修改项则须通过条目校验，修改权限和位置冲突由日记对象处理。
"""

from dataclasses import dataclass, replace
from enum import StrEnum

from shared.errors import StoredPayloadError

from ..json_reading import JsonReader
from .document import DailyChange, DailyChangeOperation, DailyDocument, DailyEntryError


class DailyReviewDecision(StrEnum):
    """审核结果。"""

    PASS = "pass"
    REVISED = "revised"  # 审核模型直接给出更正。
    REJECT = "reject"  # 交回生成模型处理。


class DailyIssueSeverity(StrEnum):
    """审核问题的严重程度，只有严重问题允许整篇驳回。"""

    CRITICAL = "critical"
    MAJOR = "major"
    MINOR = "minor"


class DailyIssueType(StrEnum):
    """日记审核问题分类，供审核提示词和输出解析器共用。"""

    UNSUPPORTED_CLAIM = "unsupported_claim"  # 原文不足以支持该判断。
    WRONG_ATTRIBUTION = "wrong_attribution"  # 混淆发言人或行为主体。
    INCORRECT_FACT = "incorrect_fact"
    MISSING_NEGATION = "missing_negation"  # 遗漏否定导致原意反转。
    CORRECTION_NOT_APPLIED = "correction_not_applied"  # 仍沿用已被更正的说法。
    TIME_ERROR = "time_error"
    EMOTION_ERROR = "emotion_error"
    INVALID_SOURCE = "invalid_source"
    SCHEMA_ERROR = "schema_error"
    UNCLEAR_WORDING = "unclear_wording"
    CATEGORY_MISMATCH = "category_mismatch"  # 条目放错栏目。
    LOW_MEMORY_VALUE = "low_memory_value"
    DUPLICATION = "duplication"


@dataclass(frozen=True)
class DailyReviewIssue:
    """单条审核意见，来源无法核实时保留描述并清空引用。

    Attributes:
        entry_id: 问题涉及的条目临时编号、标题或栏目位置。
        severity: 问题严重程度枚举。
        type: 审核问题分类枚举。
        description: 给返工或人工查看的问题具体说明。
        source_turn_ids: 核实后的真实来源回合标识元组；无法核实时为空。
    """

    entry_id: str
    severity: DailyIssueSeverity
    type: DailyIssueType
    description: str
    source_turn_ids: tuple[str, ...]

    @classmethod
    def from_json(cls, value: object) -> "DailyReviewIssue":
        """从任务进度恢复一条审核意见。

        Args:
            value: 已保存的审核意见对象。

        Returns:
            带严重程度、问题分类和真实回合标识的意见，来源可为空。

        Raises:
            StoredPayloadError: 字段结构、枚举或回合标识无效。
        """
        reader = JsonReader(StoredPayloadError)
        issue = reader.read_entry(value, "审核意见", {
            "entry_id", "severity", "type", "description", "source_turn_ids",
        })
        refs = issue["source_turn_ids"]
        return cls(
            entry_id=reader.read_text(issue["entry_id"], "审核位置"),
            severity=reader.read_enum(DailyIssueSeverity, issue["severity"], "严重程度"),
            type=reader.read_enum(DailyIssueType, issue["type"], "审核问题类型"),
            description=reader.read_text(issue["description"], "审核说明"),
            source_turn_ids=() if refs == [] else reader.read_identifiers(refs, "审核来源"),
        )

    def to_json(self) -> dict[str, object]:
        """将审核意见序列化为任务进度字段。

        Returns:
            含真实回合标识的字典，修改请求再按原编号表转换。
        """
        return {
            "entry_id": self.entry_id, "severity": self.severity.value, "type": self.type.value,
            "description": self.description, "source_turn_ids": list(self.source_turn_ids),
        }


@dataclass(frozen=True)
class DailyRevision:
    """一批已解析的局部修改，错误按原始位置记录，便于只反馈失败项。

    Attributes:
        entry_changes: 已通过校验的条目增删改操作元组。
        revised_title: 修订后的新标题；未改动标题时为 None。
        errors: 解析期间收集到的全部错误说明。
        invalid_entries: 被摘出等待局部纠错的异常修改项或遗漏目标。
    """

    entry_changes: tuple[DailyChange, ...]
    revised_title: str | None
    errors: tuple[str, ...]
    invalid_entries: tuple[DailyEntryError, ...] = ()

    @staticmethod
    def _unsafe_ids(issues: tuple[DailyReviewIssue, ...]) -> set[str]:
        """提取事实、归属和引用错误涉及的目标编号。"""
        return {
            issue.entry_id for issue in issues
            if issue.type in (
                DailyIssueType.INCORRECT_FACT, DailyIssueType.WRONG_ATTRIBUTION, DailyIssueType.INVALID_SOURCE,
            )
        }

    def check_required_changes(
        self, candidate: DailyDocument, issues: tuple[DailyReviewIssue, ...],
    ) -> "DailyRevision":
        """把遗漏或冲突的危险条目加入局部纠错。

        Args:
            candidate: 分配审核编号时的原日记。
            issues: 本轮需要处理的审核意见。

        Returns:
            保留有效修改并补齐待纠错目标的修订结果。
        """
        # 只处理真实存在的原条目，标题、栏目和模型编造的编号不触发删除。
        required = self._unsafe_ids(issues).intersection(candidate.assign_entry_ids())
        targets = [change.entry_id for change in self.entry_changes]
        unresolved = {key for key in required if targets.count(key) != 1}
        if not unresolved:
            return self

        # 重复操作会被合并器整体撤销，先移除冲突项，让后续纠错能单独生效。
        remaining = unresolved.difference(item.entry_id for item in self.invalid_entries)
        missing = []
        for index, issue in enumerate(issues):
            if issue.entry_id in remaining:
                reason = f"{issue.description}，请返回一次替换或删除"
                missing.append(DailyEntryError("issues", index, issue.entry_id, None, (reason,)))
                remaining.remove(issue.entry_id)
        return replace(
            self, entry_changes=tuple(c for c in self.entry_changes if c.entry_id not in unresolved),
            invalid_entries=(*self.invalid_entries, *missing),
            errors=(*self.errors, *(item.errors[0] for item in missing)),
        )

    def discard_unresolved_entries(
        self, issues: tuple[DailyReviewIssue, ...], pending: tuple[DailyEntryError, ...],
    ) -> "DailyRevision":
        """纠错耗尽后，为仍有事实、归属或引用错误的原条目补上删除操作。

        Args:
            issues: 审核模型针对原候选给出的意见。
            pending: 最后一轮仍未修好的条目。

        Returns:
            保留有效修改并按原编号追加删除操作的修订结果。
        """
        # 以审核意见确定风险，不能因为模型改写时填错编号就删除原本正确的内容。
        unsafe_ids = self._unsafe_ids(issues)
        # 同一目标可能同时返回有效和无效操作，优先保留通过校验的修改。
        unsafe_ids.difference_update(change.entry_id for change in self.entry_changes)
        deletions = []
        for item in pending:
            if item.entry_id in unsafe_ids:
                deletions.append(DailyChange(DailyChangeOperation.DELETE, item.entry_id))
                unsafe_ids.remove(item.entry_id)
        return replace(self, entry_changes=(*self.entry_changes, *deletions))


@dataclass(frozen=True)
class DailyReviewResult:
    """保留审核决定和意见，现有整篇审核与局部修改分开接收。

    Attributes:
        decision: 审核结论（通过、局部修订或驳回返工）。
        summary: 审核结论的总体摘要说明。
        issues: 本轮审核提出的全部意见元组。
        revision: 整篇审核模式下直接返回的修订后日记；未提供时为 None。
        daily_revision: 局部修改模式下解析出的条目修订集合；未提供时为 None。
    """

    decision: DailyReviewDecision
    summary: str
    issues: tuple[DailyReviewIssue, ...]
    revision: DailyDocument | None = None
    daily_revision: DailyRevision | None = None

    @property
    def rejection(self) -> str | None:
        """返回当前生成器需要的返工原因。"""
        return self.summary if self.decision == DailyReviewDecision.REJECT else None
