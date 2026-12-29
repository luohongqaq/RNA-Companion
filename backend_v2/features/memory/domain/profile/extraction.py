"""定义用户画像提取阶段的输入、编号映射、候选模型与解析结果。

与 `domain/event/generation.py` 和 `domain/event/extraction.py` 保持一致：
模型仅引用窗口内整数回合编号 `source_turn_ids`，后端根据 `UserProfileTurnEvidence`
核验归属、自动回填 `evidence_quotes` 并取最晚回合时间作为 `acquired_at`。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Generic, Sequence, TypeVar

from contracts.memory import UserProfileCategory
from shared.llm_output import LlmOutputError
from shared.time import BackendTime

from ..generation_input import WindowContext

TurnT = TypeVar("TurnT")
InheritedT = TypeVar("InheritedT")
ProfileT = TypeVar("ProfileT")


class UserProfileOutputError(LlmOutputError):
    """用户画像提取或审核输出的协议与业务校验错误。"""


class UserProfileSelectionDecision(StrEnum):
    """提取与审核取舍说明共用的判定类型（保留或排除）。"""

    KEEP = "keep"
    EXCLUDE = "exclude"


class UserProfileExplicitAction(StrEnum):
    """用户在对话中明确发出的画像记住或忘记指令。"""

    REMEMBER = "remember"
    FORGET = "forget"


@dataclass(frozen=True)
class UserProfileSelectionNote:
    """调试用取舍说明，记录容易混淆内容的保留或排除理由。

    Attributes:
        item: 需要说明的内容摘要。
        decision: 保留或排除判定。
        reason: 一句话理由。
        source_turn_ids: 还原后的真实回合标识元组。
    """

    item: str
    decision: UserProfileSelectionDecision
    reason: str
    source_turn_ids: tuple[str, ...]

    @classmethod
    def from_json(cls, data: dict) -> UserProfileSelectionNote:
        """从提取或审核进度恢复一条取舍说明。"""
        return cls(
            item=data["item"], decision=UserProfileSelectionDecision(data["decision"]),
            reason=data["reason"], source_turn_ids=tuple(data["source_turn_ids"]),
        )


@dataclass(frozen=True)
class UserProfileTurnEvidence:
    """单轮对话的真实标识、最晚消息时间与用户原文，用于后端自动回填证据。

    Attributes:
        turn_number: 本次请求内分配的从 1 开始整数编号。
        turn_id: 真实对话回合标识。
        window_id: 原始回合所属窗口，补偿时可能早于当前任务窗口。
        acquired_at: 该轮用户消息中最晚的发生时间（UTC）。
        user_messages: 该轮用户发言的原始文本元组（用于回填 `evidence_quotes`）。
    """

    turn_number: int
    turn_id: str
    window_id: str
    acquired_at: datetime
    user_messages: tuple[str, ...]

    def to_json(self) -> dict[str, Any]:
        """序列化为可持久化到任务进度的字典。"""
        return {
            "turn_number": self.turn_number,
            "turn_id": self.turn_id,
            "window_id": self.window_id,
            "acquired_at": BackendTime.utc(self.acquired_at).isoformat(),
            "user_messages": list(self.user_messages),
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> UserProfileTurnEvidence:
        """从任务进度快照还原单轮证据元数据。"""
        return cls(
            turn_number=int(data["turn_number"]),
            turn_id=str(data["turn_id"]),
            window_id=str(data["window_id"]),
            acquired_at=BackendTime.utc(datetime.fromisoformat(str(data["acquired_at"]))),
            user_messages=tuple(str(item) for item in data["user_messages"]),
        )


@dataclass(frozen=True)
class UserProfileCandidate:
    """阶段 1 提取并通过校验的单条用户画像候选。

    Attributes:
        category: 归属的 7 大互斥栏目之一。
        related_categories: 可选 0–2 个相邻候选栏目，用于审核阶段扩大查重范围。
        name: 简短画像标题。
        statement: 1–2 句原子结论。
        rationale: 原因或适用背景；原文未提时为 None。
        usage_scenarios: 未来适用的对话场景元组（1–3 条）。
        explicit_action: 显式记住或忘记指令；自然流露时为 None。
        source_turn_ids: 还原后的真实来源回合标识元组。
        evidence_quotes: 由后端按来源回合自动填补的用户原话元组。
        acquired_at: 由后端取来源回合中最晚消息时间算出的得知时间（UTC）。
    """

    category: UserProfileCategory
    name: str
    statement: str
    rationale: str | None
    usage_scenarios: tuple[str, ...]
    explicit_action: UserProfileExplicitAction | None
    source_turn_ids: tuple[str, ...]
    evidence_quotes: tuple[str, ...]
    acquired_at: datetime
    related_categories: tuple[UserProfileCategory, ...] = ()

    @classmethod
    def from_evidence(
        cls, evidence: Sequence[UserProfileTurnEvidence], **fields,
    ) -> UserProfileCandidate:
        """从同一组来源回合推导原话和获知时间，供首次解析与进度恢复共用。

        Args:
            evidence: 按引用顺序排列的来源回合。
            **fields: 已校验的画像正文和分类字段。

        Returns:
            带真实回合标识与去重原话的候选。
        """
        quotes = dict.fromkeys(message for turn in evidence for message in turn.user_messages)
        return cls(
            **fields,
            source_turn_ids=tuple(turn.turn_id for turn in evidence),
            evidence_quotes=tuple(quotes),
            acquired_at=max(turn.acquired_at for turn in evidence),
        )

    def to_fields(self) -> dict[str, object]:
        """提取正文和分类字段，来源编号由存储或审核调用方分别填写。"""
        return {
            "category": self.category,
            "related_categories": list(self.related_categories),
            "name": self.name,
            "statement": self.statement,
            "rationale": self.rationale,
            "usage_scenarios": list(self.usage_scenarios),
            "explicit_action": self.explicit_action,
        }


@dataclass(frozen=True)
class UserProfileExtraction:
    """单路用户画像提取的完整解析结果。

    Attributes:
        candidates: 通过校验的候选画像元组；无画像价值时为空元组。
        selection_notes: 取舍说明元组。
    """

    candidates: tuple[UserProfileCandidate, ...]
    selection_notes: tuple[UserProfileSelectionNote, ...]

    def to_json(self) -> dict[str, object]:
        """保存单路提取结论，原话和获知时间由共享证据表恢复。"""
        candidates = []
        for candidate in self.candidates:
            fields = candidate.to_fields()
            fields["source_turn_ids"] = list(candidate.source_turn_ids)
            candidates.append(fields)
        return {
            "candidates": candidates,
            "selection_notes": [asdict(note) for note in self.selection_notes],
        }

    @classmethod
    def from_json(
        cls, data: dict, evidence_by_id: dict[str, UserProfileTurnEvidence],
    ) -> UserProfileExtraction:
        """按真实回合标识从生成快照恢复候选，避免再次解析模型原文。

        Args:
            data: 一路提取保存的候选和取舍说明。
            evidence_by_id: 本批原文中每个回合的证据。

        Returns:
            与生成阶段一致的单路提取结果。
        """
        candidates = []
        for item in data["candidates"]:
            evidence = [evidence_by_id[key] for key in item["source_turn_ids"]]
            action = item["explicit_action"]
            candidates.append(UserProfileCandidate.from_evidence(
                evidence,
                category=UserProfileCategory(item["category"]),
                related_categories=tuple(UserProfileCategory(value) for value in item["related_categories"]),
                name=item["name"],
                statement=item["statement"],
                rationale=item["rationale"],
                usage_scenarios=tuple(item["usage_scenarios"]),
                explicit_action=UserProfileExplicitAction(action) if action is not None else None,
            ))
        notes = tuple(UserProfileSelectionNote.from_json(note) for note in data["selection_notes"])
        return cls(tuple(candidates), notes)


@dataclass(frozen=True)
class UserProfileInput(Generic[TurnT, InheritedT, ProfileT]):
    """用户画像提取取材结果，包含本批完整对话、前情与角色资料。

    Attributes:
        source_window_ids: 按封存顺序排列的来源窗口，最后一项是本次任务窗口。
        conversation_id: 所属对话标识。
        character_id: 所属角色标识。
        profile: 角色资料（用于渲染称呼与极简角色背景）。
        window_context: 封存窗口的完整回合与前驱上下文。
    """

    source_window_ids: tuple[str, ...]
    conversation_id: str
    character_id: str
    profile: ProfileT
    window_context: WindowContext[TurnT, InheritedT]


@dataclass(frozen=True)
class UserProfileReviewSource:
    """生成阶段保存的审核材料快照，供 10.3 审核阶段直接恢复输入。

    Attributes:
        source_window_ids: 本次审核所依据的全部窗口，用于重新领取和提交时核对。
        character_id: 所属角色标识。
        user_appellation: 生成时锁定的用户称呼。
        payload: 传给模型的 `CHARACTER_CONTEXT`、`WINDOW_TURNS`、`INHERITED_CONTEXT`。
        turn_evidences: 整数回合编号到真实回合、原话与最晚时间的映射元组。
    """

    source_window_ids: tuple[str, ...]
    character_id: str
    user_appellation: str
    payload: dict[str, Any]
    turn_evidences: tuple[UserProfileTurnEvidence, ...]

    def to_json(self) -> dict[str, Any]:
        """序列化审核快照。"""
        return {
            "source_window_ids": list(self.source_window_ids),
            "character_id": self.character_id,
            "user_appellation": self.user_appellation,
            "payload": self.payload,
            "turn_evidences": [item.to_json() for item in self.turn_evidences],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> UserProfileReviewSource:
        """从任务进度中还原审核快照。"""
        return cls(
            source_window_ids=tuple(data["source_window_ids"]),
            character_id=str(data["character_id"]),
            user_appellation=str(data["user_appellation"]),
            payload=dict(data["payload"]),
            turn_evidences=tuple(UserProfileTurnEvidence.from_json(item) for item in data["turn_evidences"]),
        )


@dataclass(frozen=True)
class UserProfileExtractionRequest:
    """提交给画像提取模型和解析器的完整请求。

    Attributes:
        system_prompt: 已渲染用户称呼的提取系统提示词。
        payload: 模型用户消息 JSON 载荷。
        source_window_ids: 本批全部来源窗口，顺序与编号表一致。
        character_id: 所属角色标识。
        user_appellation: 用户称呼。
        turn_evidences: 本次请求内所有可引用回合的证据元数据元组。
    """

    system_prompt: str
    payload: dict[str, Any]
    source_window_ids: tuple[str, ...]
    character_id: str
    user_appellation: str
    turn_evidences: tuple[UserProfileTurnEvidence, ...]

    def evidence_by_turn_number(self) -> dict[int, UserProfileTurnEvidence]:
        """构造从整数回合编号到证据元数据的查找表。"""
        return {item.turn_number: item for item in self.turn_evidences}

    def review_source(self) -> UserProfileReviewSource:
        """抽取审核阶段所需的稳定材料快照。"""
        return UserProfileReviewSource(
            source_window_ids=self.source_window_ids,
            character_id=self.character_id,
            user_appellation=self.user_appellation,
            payload=self.payload,
            turn_evidences=self.turn_evidences,
        )
