"""定义单角色用户画像的不可变版本正文模型、指纹计算与公开视图转换。

与 `EventCard`、`TopicDocument`、`DailyDocument` 保持同一套 `content_hash()`、
`to_json()`、`from_stored()`、`to_public_content()` 契约，正文 JSON 统一存储在
`memory_document_versions(kind='profile')`，由 `SnapshotReader` 按固定版本还原校验。
`acquired_at` 记录支撑该画像的所有来源回合中最晚的发生时间（UTC）；
`evidence_quotes` 与 `evidence_turn_ids` 仅保留在内部文档中供审核核验，不暴露给在线召回。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from contracts.memory import (
    UserProfileCategory,
    UserProfileContent,
    UserProfileOperation,
    UserProfileStatus,
)
from shared.time import BackendTime

USER_PROFILE_FORMAT_VERSION = 1


def _require_non_empty_text(value: object, label: str) -> str:
    """校验并返回去除首尾空白的非空文本。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}不能为空。")
    return value.strip()


def _normalize_optional_text(value: object, label: str) -> str | None:
    """校验可选文本，空白串归一为 None。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label}必须是文本或 null。")
    cleaned = value.strip()
    return cleaned or None


def _normalize_text_tuple(value: object, label: str) -> tuple[str, ...]:
    """校验并去重保序地归一化字符串列表。"""
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{label}必须是字符串序列。")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{label}中的每项都必须是非空文本。")
        cleaned = item.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return tuple(result)


@dataclass(frozen=True, kw_only=True)
class UserProfileDocument:
    """单条用户画像在某一正式版本下的完整不可变正文。

    Attributes:
        fact_id: 画像文档唯一标识。
        character_id: 所属角色标识（单角色专属）。
        category: 7 大固定分类枚举之一。
        name: 简短标题，便于目录浏览。
        statement: 一句话原子结论。
        acquired_at: 得知时间，取支撑该画像的来源回合中最晚的发生时间（UTC）。
        rationale: 原因或适用背景；无时为 None。
        usage_scenarios: 未来哪些对话场景会用到该画像（1–3 条）。
        evidence_quotes: 由后端按 `evidence_turn_ids` 自动填补的用户逐字原话元组（仅内部审核用）。
        evidence_turn_ids: 来源对话回合标识元组。
        status: 本版状态（active / archived）。
        operation: 产生本版的变更操作枚举（add / revise / archive / merge）。
        change_reason: 本次变更或撤下的原因说明；无时为 None。
        source_window_id: 触发本版产出的来源窗口标识；无时为 None。
        format_version: 存储格式版本号。
    """

    fact_id: str
    character_id: str
    category: UserProfileCategory
    name: str
    statement: str
    acquired_at: datetime
    rationale: str | None = None
    usage_scenarios: tuple[str, ...] = ()
    evidence_quotes: tuple[str, ...] = ()
    evidence_turn_ids: tuple[str, ...] = ()
    status: UserProfileStatus = UserProfileStatus.ACTIVE
    operation: UserProfileOperation = UserProfileOperation.ADD
    change_reason: str | None = None
    source_window_id: str | None = None
    format_version: int = USER_PROFILE_FORMAT_VERSION

    def __post_init__(self) -> None:
        """校验必填标识、正文内容、得知时间与枚举一致性。"""
        _require_non_empty_text(self.fact_id, "画像标识")
        _require_non_empty_text(self.character_id, "角色标识")
        _require_non_empty_text(self.name, "画像标题")
        _require_non_empty_text(self.statement, "画像结论")
        if not isinstance(self.acquired_at, datetime) or self.acquired_at.tzinfo is None:
            raise ValueError("画像得知时间 acquired_at 必须为带时区的 datetime。")
        if not isinstance(self.category, UserProfileCategory):
            raise ValueError("画像分类必须是 UserProfileCategory 枚举。")
        if not isinstance(self.status, UserProfileStatus):
            raise ValueError("画像状态必须是 UserProfileStatus 枚举。")
        if not isinstance(self.operation, UserProfileOperation):
            raise ValueError("画像操作必须是 UserProfileOperation 枚举。")
        if self.format_version < 1:
            raise ValueError("格式版本号必须为正整数。")

    def content_hash(self) -> str:
        """按本版画像的语义正文、得知时间、状态与变更信息计算内容指纹。

        Returns:
            64 位十六进制 SHA-256 摘要，与 `memory_document_versions.content_hash` 对应。
        """
        payload = {
            "category": self.category.value,
            "name": self.name,
            "statement": self.statement,
            "acquired_at": BackendTime.utc(self.acquired_at).isoformat(),
            "rationale": self.rationale,
            "usage_scenarios": list(self.usage_scenarios),
            "evidence_quotes": list(self.evidence_quotes),
            "evidence_turn_ids": list(self.evidence_turn_ids),
            "status": self.status.value,
            "operation": self.operation.value,
            "change_reason": self.change_reason,
            "source_window_id": self.source_window_id,
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_json(self) -> dict[str, object]:
        """序列化为可写入 `memory_document_versions.document_json` 的字典。

        Returns:
            包含完整字段与格式版本号的 JSON 字典。
        """
        return {
            "format_version": self.format_version,
            "fact_id": self.fact_id,
            "character_id": self.character_id,
            "category": self.category.value,
            "name": self.name,
            "statement": self.statement,
            "acquired_at": BackendTime.utc(self.acquired_at).isoformat(),
            "rationale": self.rationale,
            "usage_scenarios": list(self.usage_scenarios),
            "evidence_quotes": list(self.evidence_quotes),
            "evidence_turn_ids": list(self.evidence_turn_ids),
            "status": self.status.value,
            "operation": self.operation.value,
            "change_reason": self.change_reason,
            "source_window_id": self.source_window_id,
        }

    @classmethod
    def from_stored(cls, payload: object) -> UserProfileDocument:
        """从 `memory_document_versions.document_json` 还原并校验用户画像正文。

        Args:
            payload: 反序列化后的 JSON 对象。

        Returns:
            通过结构与枚举校验的 `UserProfileDocument` 实例。

        Raises:
            ValueError: 载荷缺少必填字段、时间无时区或枚举取值非法。
        """
        if not isinstance(payload, dict):
            raise ValueError("用户画像存储载荷必须为 JSON 对象。")
        format_version = payload.get("format_version", USER_PROFILE_FORMAT_VERSION)
        if type(format_version) is not int or format_version < 1:
            raise ValueError("用户画像 format_version 必须为正整数。")
        raw_acquired_at = _require_non_empty_text(payload.get("acquired_at"), "画像得知时间")
        acquired_at = BackendTime.utc(datetime.fromisoformat(raw_acquired_at))
        return cls(
            fact_id=_require_non_empty_text(payload.get("fact_id"), "画像标识"),
            character_id=_require_non_empty_text(payload.get("character_id"), "角色标识"),
            category=UserProfileCategory(payload.get("category")),
            name=_require_non_empty_text(payload.get("name"), "画像标题"),
            statement=_require_non_empty_text(payload.get("statement"), "画像结论"),
            acquired_at=acquired_at,
            rationale=_normalize_optional_text(payload.get("rationale"), "原因与背景"),
            usage_scenarios=_normalize_text_tuple(payload.get("usage_scenarios"), "适用场景"),
            evidence_quotes=_normalize_text_tuple(payload.get("evidence_quotes"), "原话依据"),
            evidence_turn_ids=_normalize_text_tuple(payload.get("evidence_turn_ids"), "来源回合"),
            status=UserProfileStatus(payload.get("status", UserProfileStatus.ACTIVE.value)),
            operation=UserProfileOperation(payload.get("operation", UserProfileOperation.ADD.value)),
            change_reason=_normalize_optional_text(payload.get("change_reason"), "变更原因"),
            source_window_id=_normalize_optional_text(payload.get("source_window_id"), "来源窗口"),
            format_version=format_version,
        )

    def to_public_content(self) -> UserProfileContent:
        """转换为不含内部证据原话与来源回合的公开只读视图。

        Returns:
            面向在线召回与总结阶段的 `UserProfileContent`。
        """
        return UserProfileContent(
            category=self.category,
            name=self.name,
            statement=self.statement,
            rationale=self.rationale,
            usage_scenarios=self.usage_scenarios,
            status=self.status,
            operation=self.operation,
            change_reason=self.change_reason,
        )
