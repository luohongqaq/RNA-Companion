"""定义事件提取与审核共用的输入材料、编号表和请求快照。

回合编号表只收录本次待提取窗口的当日回合，排除背景与继承材料，
避免前情被单独充当新事实的证据。审核沿用生成时的材料和同日卡基线，
输出解析后的变更由 extraction 合并到同日卡。
"""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import date
from typing import Generic, TypeVar

from ..generation_input import WindowContext
from .card import CardState, EventCard, EventCardBaseline, PublishedEventCard

Turn = TypeVar("Turn")
Inherited = TypeVar("Inherited")
Profile = TypeVar("Profile")


@dataclass(frozen=True)
class EventInput(Generic[Turn, Inherited, Profile]):
    """一次事件提取所需的全部业务材料。

    Attributes:
        window_id: 当前待提取窗口标识。
        conversation_id: 窗口所属对话标识。
        character_id: 角色标识。
        acquire_date: 本次提取归属的获知日期。
        profile: 渲染后的角色资料对象。
        window_context: 窗口回合与前驱继承材料。
        source_window_ids: 本次提取覆盖的累计来源窗口标识元组。
        same_day_cards: 同日已发布的正式事件卡底稿元组。
    """

    window_id: str
    conversation_id: str
    character_id: str
    acquire_date: date
    profile: Profile
    window_context: WindowContext[Turn, Inherited]
    source_window_ids: tuple[str, ...]
    same_day_cards: tuple[PublishedEventCard, ...] = ()


@dataclass(frozen=True)
class EventNumbering:
    """一次事件请求内的回合、同日卡和旧条目整数编号表。

    Attributes:
        turn_ids: 允许引用的当日回合标识元组（1-based 编号顺序）。
        card_ids: 同日已发布的正式事件卡标识元组（1-based 编号顺序）。
        entry_ids: 同日正式事件卡内的旧条目标识元组（1-based 编号顺序）。
    """

    turn_ids: tuple[str, ...] = ()
    card_ids: tuple[str, ...] = ()
    entry_ids: tuple[str, ...] = ()

    @classmethod
    def build(
        cls, *, turn_ids: Iterable[str] = (),
        card_ids: Iterable[str] = (), entry_ids: Iterable[str] = (),
    ) -> "EventNumbering":
        """按出现顺序去重并建立三套独立编号表。

        Args:
            turn_ids: 允许引用的当日回合标识。
            card_ids: 同日已发布的正式事件卡标识。
            entry_ids: 同日正式事件卡内的条目标识。

        Returns:
            包含三套独立编号表的对象。
        """
        return cls(
            turn_ids=tuple(dict.fromkeys(turn_ids)),
            card_ids=tuple(dict.fromkeys(card_ids)),
            entry_ids=tuple(dict.fromkeys(entry_ids)),
        )

    def turn_number(self, turn_id: str) -> int:
        """返回回合对应的整数编号（从 1 开始）。

        Args:
            turn_id: 真实回合标识。

        Returns:
            对应的整数编号。
        """
        return self._number(self.turn_ids, turn_id, "回合")

    def turn_id(self, number: object) -> str:
        """按整数编号还原真实回合标识。

        Args:
            number: 模型返回的整数编号。

        Returns:
            对应的真实回合标识。
        """
        return self._resolve(self.turn_ids, number, "回合")

    def card_number(self, card_id: str) -> int:
        """返回同日卡对应的整数编号（从 1 开始）。

        Args:
            card_id: 真实事件卡标识。

        Returns:
            对应的整数编号。
        """
        return self._number(self.card_ids, card_id, "事件卡")

    def card_id(self, number: object) -> str:
        """按整数编号还原真实事件卡标识。

        Args:
            number: 模型返回的整数编号。

        Returns:
            对应的真实事件卡标识。
        """
        return self._resolve(self.card_ids, number, "事件卡")

    def entry_number(self, entry_id: str) -> int:
        """返回旧条目对应的整数编号（从 1 开始）。

        Args:
            entry_id: 真实条目标识。

        Returns:
            对应的整数编号。
        """
        return self._number(self.entry_ids, entry_id, "事件条目")

    def entry_id(self, number: object) -> str:
        """按整数编号还原真实条目标识。

        Args:
            number: 模型返回的整数编号。

        Returns:
            对应的真实条目标识。
        """
        return self._resolve(self.entry_ids, number, "事件条目")

    @staticmethod
    def _number(items: tuple[str, ...], value: str, label: str) -> int:
        """查找标识在编号表中的从 1 开始序号。

        Args:
            items: 按编号顺序排列的标识元组。
            value: 待查找的真实标识。
            label: 错误提示中使用的对象名称。

        Returns:
            从 1 开始的整数编号。

        Raises:
            ValueError: 标识不在当前编号表中。
        """
        try:
            return items.index(value) + 1
        except ValueError as error:
            raise ValueError(f"{label} {value} 不在本次材料里。") from error

    @staticmethod
    def _resolve(items: tuple[str, ...], number: object, label: str) -> str:
        """将模型返回的整数编号还原为真实标识。

        Args:
            items: 按编号顺序排列的标识元组。
            number: 待校验的模型编号。
            label: 错误提示中使用的对象名称。

        Returns:
            对应的真实标识。

        Raises:
            ValueError: 编号不是整数或超出当前编号表范围。
        """
        if type(number) is not int or not 1 <= number <= len(items):
            raise ValueError(f"{label}编号 {number!r} 无效或超出本次范围。")
        return items[number - 1]


@dataclass(frozen=True)
class EventReviewSource:
    """事件审核与底稿复核所需的生成快照，不含生成专用提示词。

    Attributes:
        payload: 生成请求时发给模型的材料字典副本。
        character_id: 角色标识。
        acquire_date: 本次提取归属的获知日期。
        source_window_ids: 累计来源窗口标识元组。
        numbering: 回合、同日卡与旧条目的整数编号表。
        same_day_cards: 生成时读取的同日正式事件卡快照元组。
        candidate_baselines: 用于发布前并发校验的卡片基线元组。
        turn_window_ids: 与 numbering.turn_ids 一一对应的实际来源窗口标识元组。
        user_appellation: 生成时使用的用户称呼，供审核恢复时保持一致。
    """

    payload: dict[str, object]
    character_id: str
    acquire_date: date
    source_window_ids: tuple[str, ...]
    numbering: EventNumbering
    same_day_cards: tuple[PublishedEventCard, ...] = ()
    candidate_baselines: tuple[EventCardBaseline, ...] = ()
    # 与 numbering.turn_ids 一一对应，供多窗补提时按引用追溯实际来源。
    turn_window_ids: tuple[str, ...] = ()
    # 保存生成时使用的用户称呼，确保审核合稿恢复后仍按同一称呼渲染提示词。
    user_appellation: str = ""

    def to_json(self) -> dict[str, object]:
        """序列化生成快照，原卡正文同时包含基线所需的条目标识和来源。

        Returns:
            可直接写入任务进度的审核快照。
        """
        return {
            "payload": deepcopy(self.payload),
            "character_id": self.character_id, "acquire_date": self.acquire_date.isoformat(),
            "source_window_ids": list(self.source_window_ids),
            "turn_window_ids": list(self.turn_window_ids),
            "user_appellation": self.user_appellation,
            "numbering": {key: list(ids) for key, ids in asdict(self.numbering).items()},
            "same_day_cards": [
                {"revision": item.revision, "content_hash": item.content_hash,
                 "state": item.state.value, "linked_topic_id": item.linked_topic_id, "card": item.card.to_json()}
                for item in self.same_day_cards
            ],
        }

    @classmethod
    def from_json(cls, data: dict) -> "EventReviewSource":
        """按生成时的顺序恢复同日卡和编号，避免审核重试重新取材。

        Args:
            data: 生成阶段保存的审核快照。

        Returns:
            含原始证据、称呼和同日卡版本基线的快照。
        """
        day = date.fromisoformat(data["acquire_date"])
        cards = []
        for item in data["same_day_cards"]:
            card = EventCard.from_stored(item["card"])
            cards.append(PublishedEventCard(
                card.card_id, item["revision"], item["content_hash"], card, day,
                CardState(item.get("state", CardState.STAGED)), item.get("linked_topic_id"),
            ))
        appellation = data.get("user_appellation", "")
        if not isinstance(appellation, str):
            raise ValueError("事件快照的称呼必须是字符串")
        return cls(
            payload=deepcopy(data["payload"]),
            character_id=data["character_id"], acquire_date=day,
            source_window_ids=tuple(data["source_window_ids"]), turn_window_ids=tuple(data["turn_window_ids"]),
            user_appellation=appellation,
            numbering=EventNumbering.build(**data["numbering"]), same_day_cards=tuple(cards),
            candidate_baselines=tuple(EventCardBaseline.from_published(item) for item in cards),
        )


@dataclass(frozen=True)
class EventGenerationRequest:
    """可直接交给模型和解析器的事件提取或审核请求。

    Attributes:
        system_prompt: 渲染后的系统提示词。
        payload: 发给模型的结构化输入材料字典。
        character_id: 角色标识。
        acquire_date: 本次提取归属的获知日期。
        source_window_ids: 累计来源窗口标识元组。
        numbering: 回合、同日卡与旧条目的整数编号表。
        same_day_cards: 同日已发布的正式事件卡快照元组。
        candidate_baselines: 用于发布前并发校验的卡片基线元组。
        turn_window_ids: 与 numbering.turn_ids 一一对应的实际来源窗口标识元组。
        user_appellation: 本次生成使用的用户称呼。
    """

    system_prompt: str
    payload: dict[str, object]
    character_id: str
    acquire_date: date
    source_window_ids: tuple[str, ...]
    numbering: EventNumbering
    same_day_cards: tuple[PublishedEventCard, ...] = ()
    candidate_baselines: tuple[EventCardBaseline, ...] = ()
    # 与 numbering.turn_ids 一一对应，供多窗补提时按引用追溯实际来源。
    turn_window_ids: tuple[str, ...] = ()
    # 保存生成时使用的用户称呼，供提取审核快照时沿用。
    user_appellation: str = ""

    def review_source(self) -> EventReviewSource:
        """从首次生成请求提取可持久化的审核快照。

        Returns:
            材料副本、编号表、同日卡基线和称呼，不含生成专用提示词。
        """
        return EventReviewSource(
            payload=deepcopy(self.payload),
            character_id=self.character_id,
            acquire_date=self.acquire_date,
            source_window_ids=self.source_window_ids,
            numbering=self.numbering,
            same_day_cards=self.same_day_cards,
            candidate_baselines=self.candidate_baselines,
            turn_window_ids=self.turn_window_ids,
            user_appellation=self.user_appellation,
        )
