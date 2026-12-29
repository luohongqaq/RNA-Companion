"""日记生成的材料形状与编号表。

日记原文和底稿共用从 1 开始的回合编号，消息沿用所属回合的编号。真实标识由后端
按编号表回填。生成成功后把材料和编号表随候选保存，审核从任务恢复相同的证据。
窗口取材和提示词组装由生成器及输入处理器负责。
"""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date
from typing import Generic, TypeVar

from shared.errors import StoredPayloadError

from ..generation_input import WindowContext
from ..json_reading import JsonReader
from .document import DailyChange, DailyDocument, DailyEntryError, PublishedDaily


@dataclass(frozen=True)
class DailyParseResult:
    """保留通过校验的日记条目和待纠正的问题，整体无法恢复时没有候选。

    Attributes:
        candidate: 通过校验的候选日记；整体结构损坏无法恢复时为 None。
        errors: 解析期间收集到的全部错误原因说明。
        invalid_entries: 被暂时摘出等待局部纠错的异常条目记录。
    """

    candidate: DailyDocument | None
    errors: tuple[str, ...]
    invalid_entries: tuple[DailyEntryError, ...] = ()

    def merge_corrections(self, corrections: dict[str, DailyChange]) -> "DailyParseResult":
        """按首次生成时的位置插回已修好的条目，舍弃删除项和仍未修好的条目。

        Args:
            corrections: 以原始临时编号保存的各轮有效操作。

        Returns:
            只含校验通过条目的解析结果。
        """
        if self.candidate is None:
            return self

        # 解析时已移除错误条目。按原顺序插回时，扣除同栏前面永久留空的位置。
        sections = {}
        skipped = {}
        for item in self.invalid_entries:
            field = item.field_name
            change = corrections.get(item.entry_id)
            offset = skipped.get(field, 0)
            if change is None or change.entry is None:
                skipped[field] = offset + 1
                continue
            if field not in sections:
                sections[field] = list(getattr(self.candidate, field))
            sections[field].insert(item.index - offset, change.entry)

        restored = {name: tuple(entries) for name, entries in sections.items()}
        return DailyParseResult(replace(self.candidate, **restored), ())


Turn = TypeVar("Turn")
Inherited = TypeVar("Inherited")
Profile = TypeVar("Profile")


@dataclass(frozen=True)
class DailyWindowMeta:
    """本窗的元信息。

    窗口、对话和角色标识只留给后端排任务与日志；给模型的那一份只有归属日期和
    时区，模型不需要也不该看到原始标识。

    Attributes:
        window_id: 窗口标识。
        conversation_id: 所属对话。
        character_id: 角色标识。
        memory_date: 这条任务的归属日期。
        timezone: 运行方时区名，用来核对消息的本地日期。
    """

    window_id: str
    conversation_id: str
    character_id: str
    memory_date: date
    timezone: str

    def __post_init__(self) -> None:
        """校验标识、日期与时区。

        Raises:
            ValueError: 标识或时区为空，或归属日期不是日期。
        """

        for name in ("window_id", "conversation_id", "character_id", "timezone"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} 必须是非空文本。")
        if type(self.memory_date) is not date:
            raise ValueError("归属日期必须是日期。")

    def to_payload(self) -> dict[str, object]:
        """返回模型协议里的窗口元信息。

        Returns:
            只有归属日期与时区的字典。
        """

        return {
            "memory_date": self.memory_date.isoformat(),
            "timezone": self.timezone,
        }


@dataclass(frozen=True)
class DailyInput(Generic[Turn, Inherited, Profile]):
    """一次日记生成使用的角色、日期、窗口材料和正式底稿。

    Attributes:
        window: 本次处理的窗口元信息与归属日期。
        profile: 渲染后的角色资料对象。
        window_context: 本窗口的对话回合与前驱继承材料。
        base: 同日已发布的正式日记底稿；当天首次生成时为 None。
    """

    window: DailyWindowMeta
    profile: Profile
    window_context: WindowContext[Turn, Inherited]
    base: PublishedDaily | None


@dataclass(frozen=True)
class MaterialNumbering:
    """模型看到的编号与真实标识的对应。

    日记只按回合引用。每个回合从 1 起依次编号，后端据此还原真实标识。

    Attributes:
        turn_ids: 回合标识，按编号顺序。
    """

    turn_ids: tuple[str, ...] = ()

    @classmethod
    def build(
        cls, *, turn_ids: Iterable[str] = (),
    ) -> "MaterialNumbering":
        """按材料顺序编号，重复的标识只占一个号。

        Args:
            turn_ids: 回合标识，按材料出现顺序。

        Returns:
            编号表。
        """

        return cls(turn_ids=tuple(dict.fromkeys(turn_ids)))

    def turn_number(self, turn_id: str) -> int:
        """返回一个回合的编号。

        Args:
            turn_id: 回合标识。

        Returns:
            从 1 开始的编号。

        Raises:
            ValueError: 这个回合不在本次材料里。
        """

        try:
            return self.turn_ids.index(turn_id) + 1
        except ValueError as error:
            raise ValueError(f"回合 {turn_id} 不在本次材料里。") from error

    def turn_id(self, number: object) -> str:
        """返回一个编号对应的回合标识。

        Args:
            number: 模型给的编号。

        Returns:
            回合标识。

        Raises:
            ValueError: 不是整数，或超出本次材料的范围。
        """

        if type(number) is not int or not 1 <= number <= len(self.turn_ids):
            raise ValueError(f"不存在的回合编号：{number!r}")
        return self.turn_ids[number - 1]

    def covered_turn_ids(self) -> frozenset[str]:
        """返回本次材料覆盖的回合。

        Returns:
            回合标识集合。
        """

        return frozenset(self.turn_ids)

    def allowed_turn_numbers(self) -> list[int]:
        """返回允许引用的回合编号。

        Returns:
            从 1 到回合数的整数列表。
        """

        return list(range(1, len(self.turn_ids) + 1))


@dataclass(frozen=True)
class DailyGenerationRequest:
    """一次日记生成要发给模型的东西。

    Attributes:
        system_prompt: 已经替换过称呼的系统提示词。
        payload: 模型协议要求的输入，里面只有编号和正文。
        memory_date: 归属日期。
        source_window_ids: 这一天累计的来源窗口。
        numbering: 回合编号表。
    """

    system_prompt: str
    payload: dict[str, object]
    memory_date: date
    source_window_ids: tuple[str, ...]
    numbering: MaterialNumbering

    def allowed_turn_ids(self) -> frozenset[str]:
        """返回正文可以引用的全部回合。

        Returns:
            编号表覆盖的回合；同日底稿沿用的旧回合也在其中。
        """

        return self.numbering.covered_turn_ids()

    def review_source(self) -> "DailyReviewSource":
        """从首次生成请求提取审核快照。

        Returns:
            材料副本、回合编号表和来源窗口，不含生成专用提示词。
        """
        return DailyReviewSource(deepcopy(self.payload), self.numbering, self.source_window_ids)


@dataclass(frozen=True)
class DailyReviewSource:
    """候选对应的模型材料和后台编号表。

    Attributes:
        payload: 生成请求时发给模型的脱敏材料字典副本。
        numbering: 材料回合编号与真实回合标识的映射表。
        source_window_ids: 本篇日记累计覆盖的来源窗口标识元组。
    """

    payload: dict[str, object]
    numbering: MaterialNumbering
    source_window_ids: tuple[str, ...]

    def to_json(self) -> dict[str, object]:
        """序列化审核快照。

        Returns:
            包含材料副本、按编号排列的真实回合标识和来源窗口的字典。
        """
        return {
            "payload": deepcopy(self.payload),
            "turn_ids": list(self.numbering.turn_ids),
            "source_window_ids": list(self.source_window_ids),
        }

    @classmethod
    def from_json(cls, source: object) -> "DailyReviewSource":
        """恢复生成阶段保存的审核材料。

        Args:
            source: 进度中的审核来源对象。

        Returns:
            模型材料、编号表和来源窗口。

        Raises:
            StoredPayloadError: 材料缺失或编号表损坏。
        """
        if not isinstance(source, dict):
            raise StoredPayloadError("日记候选缺少生成时的审核材料")
        payload = source.get("payload")
        # 旧候选保留生成时的回合和编号，只在读取时转换材料名。
        if isinstance(payload, dict) and "CONTEXT_ONLY_TURNS" in payload and "EARLIER_DATE_TURNS" not in payload:
            payload = payload.copy()
            payload["EARLIER_DATE_TURNS"] = payload.pop("CONTEXT_ONLY_TURNS")
        if not isinstance(payload, dict) or set(payload) != {
            "CHARACTER_CONTEXT", "WINDOW_META", "WINDOW_TURNS", "BASE_DAILY",
            "EARLIER_DATE_TURNS", "CONTINUATION_EPISODE_SUMMARY", "INHERITED_CONTEXT",
            "ALLOWED_SOURCE_TURN_IDS",
        }:
            raise StoredPayloadError("日记审核材料字段不完整或包含未知字段")
        reader = JsonReader(StoredPayloadError)
        # 保留原回合顺序，避免同一编号在重试时指向不同的原文。
        numbering = MaterialNumbering(reader.read_identifiers(source.get("turn_ids"), "回合编号"))
        if payload["ALLOWED_SOURCE_TURN_IDS"] != numbering.allowed_turn_numbers():
            raise StoredPayloadError("日记审核材料的编号表不一致")
        windows = reader.read_identifiers(source.get("source_window_ids"), "来源窗口")
        materials = deepcopy(payload)
        if "message_ids" in source:
            # 旧快照有两套编号。只移除消息上的编号，审核和返工仍沿用原文。
            inherited = materials["INHERITED_CONTEXT"] or {}
            for turns in (
                materials["WINDOW_TURNS"], materials["EARLIER_DATE_TURNS"],
                inherited.get("complete_turns", []),
            ):
                for turn in turns:
                    for message in (*turn["user_messages"], turn["accepted_reply"]):
                        message.pop("message", None)
        return cls(materials, numbering, windows)


@dataclass(frozen=True)
class DailyReviewInput:
    """审核使用的生成材料、后台编号表和已校验的候选正文。

    Attributes:
        payload: 独立的生成材料字典副本，供审核和返工使用。
        numbering: 材料回合编号与真实回合标识的映射表。
        candidate: 已通过结构校验的候选日记正文。
    """

    payload: dict[str, object]
    numbering: MaterialNumbering
    candidate: DailyDocument
