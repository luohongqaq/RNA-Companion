"""定义生成所需的材料、消息、分段预算与冻结格式。

ReplyInputProcessor 将角色材料、历史、当前输入和模型消息组装为 ReplyInput。服务首次生成和重试时
都从冻结文本恢复输入，避免重新读取已变化的材料。这里检查版本、字段并兼容缺少分段计数的旧数据，
冻结文本的持久化由对话模块负责。
"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar, Literal, Self

from shared.errors import PermanentFailure, StoredPayloadError


@dataclass(frozen=True)
class CharacterMaterial:
    """角色提供给模型的一次生成材料。

    Attributes:
        character_name: 角色名。
        user_appellation: 角色怎么称呼用户。
        card: 渲染后的角色卡（称呼已替换、列表已重建）。
        system_prompt: 追加了输出契约的系统提示词。
        poses: 可选的姿势名。
        expressions: 可选的表情名。
        default_pose: 默认姿势名；没有可用立绘时为空串。
        default_expression: 默认表情名；没有可用立绘时为空串。
        speech_language: 当前角色语音配音的目标语种（默认 `"zh"`；`"ja"` 表示启用日语双语提示词）。
    """

    character_name: str
    user_appellation: str
    card: str
    system_prompt: str
    poses: tuple[str, ...]
    expressions: tuple[str, ...]
    default_pose: str
    default_expression: str
    speech_language: str = "zh"

    @property
    def requires_japanese_speech(self) -> bool:
        """判断本次回复是否需要同步生成日语配音台词 `response_ja`。"""
        return self.speech_language.strip().lower() == "ja"

    def resolve_visuals(self, pose_name: object, expression_name: object) -> tuple[str | None, str | None]:
        """返回可用的姿势和表情，模型给的名字无效时回退到角色默认值。"""
        pose = pose_name.strip() if isinstance(pose_name, str) else None
        expression = expression_name.strip() if isinstance(expression_name, str) else None
        if pose is None or pose not in self.poses:
            pose = self.default_pose
        if expression is None or expression not in self.expressions:
            expression = self.default_expression
        return pose or None, expression or None

    def _to_frozen_fields(self) -> dict[str, Any]:
        """返回冻结格式使用的角色材料字段。"""
        return {
            "character_name": self.character_name,
            "user_appellation": self.user_appellation,
            "card": self.card,
            "system_prompt": self.system_prompt,
            "poses": list(self.poses),
            "expressions": list(self.expressions),
            "default_pose": self.default_pose,
            "default_expression": self.default_expression,
            "speech_language": self.speech_language,
        }

    @classmethod
    def _from_frozen_fields(cls, data: dict[str, Any]) -> Self:
        """从冻结字段还原角色材料。"""
        return cls(
            character_name=data["character_name"],
            user_appellation=data["user_appellation"],
            card=data["card"],
            system_prompt=data["system_prompt"],
            poses=tuple(data["poses"]),
            expressions=tuple(data["expressions"]),
            default_pose=data["default_pose"],
            default_expression=data["default_expression"],
            speech_language=str(data.get("speech_language", "zh")),
        )


@dataclass(frozen=True)
class HistoryMessage:
    """一条已经落库的消息。

    Attributes:
        role: user 或 character。
        content: 正文。
        created_at: 落库时间（UTC）；提示词里按本机时区显示到分钟。
    """

    role: str
    content: str
    created_at: datetime | None = None

    def _to_frozen_fields(self) -> dict[str, str | None]:
        """返回冻结格式使用的历史消息字段。"""
        return {
            "role": self.role,
            "content": self.content,
            "created_at": None if self.created_at is None else self.created_at.isoformat(),
        }

    @classmethod
    def _from_frozen_fields(cls, data: dict[str, Any]) -> Self:
        """从冻结字段还原历史消息。"""
        created_at = data.get("created_at")
        return cls(
            role=data["role"],
            content=data["content"],
            created_at=None if created_at is None else datetime.fromisoformat(created_at),
        )


@dataclass(frozen=True)
class ReplyContext:
    """一次生成要用到的对话上下文。

    history 只包含已经完成的回合；当前回合的消息单独给出，避免和候选回复混在一起。
    history 已经按窗口接续排好：上一窗口继承下来的原文在最前，后面是本窗口的回合。

    Attributes:
        history: 之前的消息，从旧到新。
        current_input: 当前回合用户说的话，从旧到新。
        inherited_summary: 上一段对话的摘要；第一个窗口为 None。
        recall_summary: 本轮在线记忆召回产出的可用总结；无可用记忆时为 None。
    """

    history: tuple[HistoryMessage, ...]
    current_input: tuple[HistoryMessage, ...]
    inherited_summary: str | None = None
    recall_summary: str | None = None


@dataclass(frozen=True)
class ChatMessage:
    """发给模型的一条消息。

    role 用模型协议里的名字：system / user / assistant。

    Attributes:
        role: 消息角色。
        content: 正文。
    """

    role: str
    content: str

    def _to_frozen_fields(self) -> dict[str, str]:
        """返回冻结格式使用的模型消息字段。"""
        return {"role": self.role, "content": self.content}

    @classmethod
    def _from_frozen_fields(cls, data: dict[str, str]) -> Self:
        """从冻结字段还原模型消息。"""
        return cls(role=data["role"], content=data["content"])


@dataclass(frozen=True)
class ReplyMessageSection:
    """一段排好的消息，来源写在 kind 里。

    Attributes:
        kind: material / summary / history / current_input。
        messages: 这一段的消息，按发给模型的顺序。
    """

    kind: Literal["material", "summary", "history", "current_input"]
    messages: tuple[ChatMessage, ...]


@dataclass(frozen=True)
class ReplyBudget:
    """一份冻结输入里各段材料的 token 数。

    四段合起来就是整份输入：角色材料（提示词、角色卡与固定示例）、上一段对话的
    摘要、已完成回合、当前输入（锚点、当前时间与这一轮的用户消息）。每段单独按
    消息协议计数，含这一段自己的协议开销，所以四段相加会比 `estimated_tokens` 略大。

    Attributes:
        material: 角色材料那一段。
        summary: 继承摘要那一段。
        history: 已完成回合那一段。
        current_input: 当前输入那一段。
    """

    material: int = 0
    summary: int = 0
    history: int = 0
    current_input: int = 0

    def _to_frozen_fields(self) -> dict[str, int]:
        """返回冻结格式使用的分节计数。"""
        return {
            "material": self.material,
            "summary": self.summary,
            "history": self.history,
            "current_input": self.current_input,
        }

    @classmethod
    def _from_frozen_fields(cls, data: dict[str, Any]) -> Self:
        """从冻结字段还原分节计数。"""
        return cls(
            material=data["material"],
            summary=data["summary"],
            history=data["history"],
            current_input=data["current_input"],
        )

    def has_valid_fields(self) -> bool:
        """判断四段计数是不是都成了非负整数。"""
        return all(
            type(value) is int and value >= 0
            for value in (self.material, self.summary, self.history, self.current_input)
        )


@dataclass(frozen=True)
class ReplyInput:
    """交给生成器的全部输入。

    Attributes:
        conversation_id: 所属对话。
        turn_id: 要回复的回合。
        input_version: 这次要回复的输入版本。
        material: 角色材料。
        history: 已完成的回合，从旧到新；这一层不裁剪。
        current_input: 当前回合的输入。
        inherited_summary: 上一段对话的摘要；没有时为 None。
        recall_summary: 本轮在线召回的长期记忆总结；无可用记忆时为 None。
        messages: 排好的模型消息，当前回合在末尾。
        estimated_tokens: 这份输入的 token 数，按 chat template 计入消息开销。
        section_tokens: 各段材料各自的 token 数；第 9 轮召回接进来后按它配分节上限。
        token_counter_version: 计数用的分词器版本。
    """

    conversation_id: str
    turn_id: str
    input_version: int
    material: CharacterMaterial
    history: tuple[HistoryMessage, ...]
    current_input: tuple[HistoryMessage, ...]
    messages: tuple[ChatMessage, ...]
    estimated_tokens: int
    token_counter_version: str
    inherited_summary: str | None = None
    recall_summary: str | None = None
    section_tokens: ReplyBudget = ReplyBudget()

    _FROZEN_SCHEMA_VERSION: ClassVar[int] = 2

    def to_frozen_json(self) -> str:
        """把完整输入写成键排序、分隔符紧凑的冻结 JSON。"""
        payload = {
            "schema": self._FROZEN_SCHEMA_VERSION,
            "conversation_id": self.conversation_id,
            "turn_id": self.turn_id,
            "input_version": self.input_version,
            "material": self.material._to_frozen_fields(),
            "history": [message._to_frozen_fields() for message in self.history],
            "current_input": [message._to_frozen_fields() for message in self.current_input],
            "messages": [message._to_frozen_fields() for message in self.messages],
            "estimated_tokens": self.estimated_tokens,
            "token_counter_version": self.token_counter_version,
            "inherited_summary": self.inherited_summary,
            "recall_summary": self.recall_summary,
            "section_tokens": self.section_tokens._to_frozen_fields(),
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_frozen_json(cls, payload: str) -> Self:
        """从冻结 JSON 还原生成输入。

        Args:
            payload: 冻结时保存的 JSON 文本。

        Returns:
            还原后的完整输入。

        Raises:
            StoredPayloadError: JSON 无效、版本未知、字段缺失或类型错误。
        """
        try:
            data = json.loads(payload)
        except (TypeError, ValueError) as exc:
            raise StoredPayloadError("冻结的输入不是合法 JSON。") from exc
        if not isinstance(data, dict) or data.get("schema") != cls._FROZEN_SCHEMA_VERSION:
            raise StoredPayloadError("冻结的输入版本不认识。")
        try:
            reply_input = cls(
                conversation_id=data["conversation_id"],
                turn_id=data["turn_id"],
                input_version=data["input_version"],
                material=CharacterMaterial._from_frozen_fields(data["material"]),
                history=tuple(HistoryMessage._from_frozen_fields(item) for item in data["history"]),
                current_input=tuple(
                    HistoryMessage._from_frozen_fields(item) for item in data["current_input"]
                ),
                messages=tuple(ChatMessage._from_frozen_fields(item) for item in data["messages"]),
                estimated_tokens=data["estimated_tokens"],
                token_counter_version=data["token_counter_version"],
                inherited_summary=data["inherited_summary"],
                # 第 9 轮之前的冻结输入没有 recall_summary：按 None 向下兼容。
                recall_summary=data.get("recall_summary"),
                # 第 22 版之前的冻结输入没有这一段：按 0 读，预算照常。
                section_tokens=(
                    ReplyBudget()
                    if data.get("section_tokens") is None
                    else ReplyBudget._from_frozen_fields(data["section_tokens"])
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StoredPayloadError("冻结的输入缺少字段。") from exc
        if not reply_input._has_valid_frozen_fields():
            raise StoredPayloadError("冻结的输入格式不对。")
        return reply_input

    def _has_valid_frozen_fields(self) -> bool:
        """检查从存档还原的标识、计数和消息字段。"""
        texts = (self.conversation_id, self.turn_id, self.token_counter_version)
        counts = (self.input_version, self.estimated_tokens)
        messages = (*self.history, *self.current_input, *self.messages)
        return (
            all(isinstance(value, str) and value for value in texts)
            and all(type(value) is int and value >= 0 for value in counts)
            and (self.inherited_summary is None or isinstance(self.inherited_summary, str))
            and (self.recall_summary is None or isinstance(self.recall_summary, str))
            and self.section_tokens.has_valid_fields()
            and all(isinstance(item.role, str) and isinstance(item.content, str) for item in messages)
        )


class ReplyContextTooLarge(PermanentFailure):
    """输入超过了配置的 token 上限。

    默认不设上限；只有显式配置了上限才会出现，表示模型吃不下这么多内容。
    重试不会变小，所以任务层见到它直接收尾。
    """

    code = "reply_context_too_large"
