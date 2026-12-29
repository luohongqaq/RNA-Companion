"""定义事件卡正文、条目、正式版本及提交前复核所需的基线。

每条记录带获知日、来源回合和证据原话，续写沿用原卡标识。生成时从正式卡提取
版本和条目来源，供仓储提交前识别正文编辑或补证。批量变更由 extraction 组织。
"""

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from typing import TypeVar
from uuid import NAMESPACE_URL, uuid5

from contracts.memory import EventCardEntryView, EventCardMemoryContent
from shared.errors import StoredPayloadError


# 正文格式版本：条目结构或哈希口径改了就加一。
EVENT_CARD_FORMAT_VERSION = 1


class CardActor(StrEnum):
    """这条记录里实际做事的人。"""

    USER = "user"
    CHARACTER = "assistant"  # 正文协议用 assistant 表示角色本人。
    OTHER = "other"

    @property
    def label(self) -> str:
        """返回渲染用的中文主体。

        Returns:
            对方、我或其他人。
        """

        return {"user": "对方", "assistant": "我", "other": "其他人"}[self.value]


class CardState(StrEnum):
    """卡片在长期记忆里的位置。"""

    STAGED = "staged"  # 尚未关联主题，可作为独立卡片参与后续整合。
    LINKED = "linked"  # 已关联主题，检索时可通过卡片定位主题。
    DISCARDED = "discarded"


@dataclass(frozen=True, kw_only=True)
class CardEntry:
    """卡片里的一条记录，进展与计划共用。

    Attributes:
        actor: 实际行为者。
        statement: 用角色自己的话概括的一句话，不抄原文。
        acquire_time: 获知日，按这条消息的本地日期。
        source_turn_ids: 依据的回合，至少一条且不重复。
        evidence_quotes: 支撑这条记录的非空原话。
        entry_id: 卡内稳定标识；新条目由执行器按写入位置生成。
        corrects_entry_id: 被这条记录更正的旧条目；新条目为空。
    """

    actor: CardActor
    statement: str
    acquire_time: date
    source_turn_ids: tuple[str, ...]
    evidence_quotes: tuple[str, ...]
    entry_id: str | None = None
    corrects_entry_id: str | None = None

    def __post_init__(self) -> None:
        """校验主体、正文、日期、来源、证据与更正关系。

        Raises:
            ValueError: 任一项不合约定，例如来源为空、日期不是 date、更正指向自己。
        """

        if not isinstance(self.actor, CardActor):
            raise ValueError("事件主体必须是 user、assistant 或 other。")
        if not isinstance(self.statement, str) or not self.statement.strip():
            raise ValueError("事件条目必须为非空文本。")
        if type(self.acquire_time) is not date:
            raise ValueError("获知日必须是日期。")
        if (
            not self.source_turn_ids
            or any(not isinstance(item, str) or not item for item in self.source_turn_ids)
            or len(self.source_turn_ids) != len(set(self.source_turn_ids))
        ):
            raise ValueError("事件条目必须引用至少一条不重复的回合。")
        if not self.evidence_quotes or any(
            not isinstance(item, str) or not item.strip() for item in self.evidence_quotes
        ):
            raise ValueError("事件条目必须附至少一条非空原话。")
        if self.corrects_entry_id is not None and self.corrects_entry_id == self.entry_id:
            raise ValueError("条目不能更正自己。")

    def collect_hash_fields(self, other_time: date | None) -> tuple:
        """返回参与内容指纹的字段。

        证据和来源不算正文：只补证据不该让正文升版。

        Args:
            other_time: 进展的发生日，或计划的约定日。

        Returns:
            供哈希用的元组。
        """

        return (
            self.entry_id,
            self.actor.value,
            self.statement,
            self.acquire_time.isoformat(),
            other_time.isoformat() if other_time is not None else None,
            self.corrects_entry_id,
        )

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的条目。

        Returns:
            条目字典，由子类补齐自己的日期字段。
        """

        return {
            "actor": self.actor.value,
            "statement": self.statement,
            "acquire_time": self.acquire_time.isoformat(),
            "source_turn_ids": list(self.source_turn_ids),
            "evidence_quotes": list(self.evidence_quotes),
            "entry_id": self.entry_id,
            "corrects_entry_id": self.corrects_entry_id,
        }

    @classmethod
    def _read_stored_fields(cls, value: object, *, date_field: str | None = None) -> dict[str, object]:
        """从存量 JSON 里读出一条条目的构造参数。

        进展与计划只差一个日期字段，公共字段在这里读一次；多出来的键直接拒绝，
        免得旧数据带进来看不见的字段。

        Args:
            value: 库里存的条目 JSON。
            date_field: 子类自己的可空日期字段名；基类没有时为 None。

        Returns:
            可以直接传给构造器的字段字典。

        Raises:
            ValueError: 不是对象、缺字段、日期无法解析或出现协议外的键。
        """

        if not isinstance(value, dict):
            raise ValueError("卡片条目必须是对象。")
        allowed = {
            "actor", "statement", "acquire_time", "source_turn_ids",
            "evidence_quotes", "entry_id", "corrects_entry_id",
        }
        if date_field is not None:
            allowed.add(date_field)
        unknown = set(value) - allowed
        if unknown:
            raise ValueError("卡片条目包含协议外字段：" + "、".join(sorted(unknown)))
        fields: dict[str, object] = {
            "actor": CardActor(value["actor"]),
            "statement": value["statement"],
            "acquire_time": date.fromisoformat(value["acquire_time"]),
            "source_turn_ids": tuple(value["source_turn_ids"]),
            "evidence_quotes": tuple(value["evidence_quotes"]),
            "entry_id": value.get("entry_id"),
            "corrects_entry_id": value.get("corrects_entry_id"),
        }
        if date_field is not None:
            raw = value.get(date_field)
            fields[date_field] = date.fromisoformat(raw) if raw else None
        return fields


@dataclass(frozen=True, kw_only=True)
class CardEvent(CardEntry):
    """一件已经发生的事。

    Attributes:
        occurrence_time: 实际发生日；不确定时为空，不拿获知日顶替。
    """

    occurrence_time: date | None = None

    def __post_init__(self) -> None:
        """在公共校验之外核对发生日。

        Raises:
            ValueError: 发生日不是日期，或公共字段不合法。
        """

        super().__post_init__()
        if self.occurrence_time is not None and type(self.occurrence_time) is not date:
            raise ValueError("发生日必须是日期或 null。")

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的进展条目。

        Returns:
            条目字典。
        """

        return {
            **super().to_json(),
            "occurrence_time": (
                self.occurrence_time.isoformat() if self.occurrence_time is not None else None
            ),
        }

    @classmethod
    def from_stored(cls, value: object) -> "CardEvent":
        """把库里存的一条进展读回来。

        Args:
            value: 库里存的条目 JSON。

        Returns:
            进展条目。

        Raises:
            ValueError: 结构、字段或日期不合法。
        """

        return cls(**cls._read_stored_fields(value, date_field="occurrence_time"))


@dataclass(frozen=True, kw_only=True)
class CardPlan(CardEntry):
    """一件还没发生的事；约定日不代表已经发生。

    Attributes:
        target_time: 约定的目标日；没定日子时为空。
    """

    target_time: date | None = None

    def __post_init__(self) -> None:
        """在公共校验之外核对目标日。

        Raises:
            ValueError: 目标日不是日期，或公共字段不合法。
        """

        super().__post_init__()
        if self.target_time is not None and type(self.target_time) is not date:
            raise ValueError("目标日必须是日期或 null。")

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的计划条目。

        Returns:
            条目字典。
        """

        return {
            **super().to_json(),
            "target_time": (
                self.target_time.isoformat() if self.target_time is not None else None
            ),
        }

    @classmethod
    def from_stored(cls, value: object) -> "CardPlan":
        """把库里存的一条计划读回来。

        Args:
            value: 库里存的条目 JSON。

        Returns:
            计划条目。

        Raises:
            ValueError: 结构、字段或日期不合法。
        """

        return cls(**cls._read_stored_fields(value, date_field="target_time"))


Entry = TypeVar("Entry", CardEvent, CardPlan)


@dataclass(frozen=True, kw_only=True)
class EventCard:
    """一张事件卡片。

    Attributes:
        card_id: 卡片标识；新卡由执行器生成，续写沿用旧卡。
        character_id: 角色标识。
        name: 卡片名称。
        events: 已经发生的事件。
        plans: 未来的计划。
        context: 检索用的背景，只写有原文支持的内容；08.3a 决定是否填。
        forgetfulness: 0 长期保留，1 允许随时间淡出。
        format_version: 正文格式版本。
    """

    card_id: str
    character_id: str
    name: str
    events: tuple[CardEvent, ...] = ()
    plans: tuple[CardPlan, ...] = ()
    context: str | None = None
    forgetfulness: int = 1
    format_version: int = EVENT_CARD_FORMAT_VERSION

    def __post_init__(self) -> None:
        """校验卡名、条目类型、标识唯一与卡内更正关系。

        Raises:
            ValueError: 卡名为空、没有条目、条目类型不对、标识重复或更正指向卡外。
        """

        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("卡片名称必须为非空文本。")
        if any(not isinstance(item, CardEvent) for item in self.events):
            raise ValueError("events 只能放已经发生的事件。")
        if any(not isinstance(item, CardPlan) for item in self.plans):
            raise ValueError("plans 只能放未来的计划。")
        if not self.events and not self.plans:
            raise ValueError("卡片必须至少有一条进展或一条计划。")
        if type(self.forgetfulness) is not int or self.forgetfulness not in (0, 1):
            raise ValueError("淡忘属性必须是 0 或 1。")
        self._check_entry_identity()

    @classmethod
    def create(
        cls, *, character_id: str, acquire_date: date, source_window_ids: tuple[str, ...],
        index: int, name: str, events: tuple[CardEvent, ...], plans: tuple[CardPlan, ...],
        forgetfulness: int,
    ) -> "EventCard":
        """按本批来源和输出位置创建新卡并分配稳定条目标识。

        Args:
            character_id: 角色标识。
            acquire_date: 任务获知日。
            source_window_ids: 本批原文所属窗口。
            index: 模型输出中从零开始的卡片位置。
            name: 卡名。
            events: 已发生的事件。
            plans: 未来计划。
            forgetfulness: 卡片淡忘属性。

        Returns:
            可供后续阶段使用的新卡。
        """
        seed = json.dumps(
            ["event", character_id, acquire_date.isoformat(), list(source_window_ids), index, name],
            ensure_ascii=False,
        )
        return cls(
            card_id=str(uuid5(NAMESPACE_URL, seed)), character_id=character_id, name=name,
            events=events, plans=plans, forgetfulness=forgetfulness,
        ).fill_entry_ids()

    def apply_changes(
        self, event_changes: tuple[CardEvent, ...], plan_changes: tuple[CardPlan, ...], forgetfulness: int,
    ) -> "EventCard":
        """按旧条目标识续写同日卡，保持原有顺序和更正关系。

        Args:
            event_changes: 本次提交的事件。
            plan_changes: 本次提交的计划。
            forgetfulness: 本次采用的淡忘属性。

        Returns:
            合并后的完整事件卡，原卡保持不变。
        """
        return replace(
            self, events=self._merge_entries(self.events, event_changes),
            plans=self._merge_entries(self.plans, plan_changes), forgetfulness=forgetfulness,
        ).fill_entry_ids()

    @staticmethod
    def _merge_entries(original: tuple[Entry, ...], changes: tuple[Entry, ...]) -> tuple[Entry, ...]:
        """将更新放回原位，新增事件、计划和更正追加在栏目末尾。

        Args:
            original: 原卡同一栏目的完整条目。
            changes: 解析器已核对栏目和唯一性的变更，新条目标识为空。

        Returns:
            保留历史证据的完整栏目。
        """
        positions = {entry.entry_id: index for index, entry in enumerate(original)}
        merged = list(original)
        for change in changes:
            if change.entry_id is None:
                merged.append(change)
                continue

            # 旧条目原位更新，保留历史来源和证据。
            index = positions[change.entry_id]
            old = original[index]
            merged[index] = replace(
                change,
                source_turn_ids=tuple(dict.fromkeys((*old.source_turn_ids, *change.source_turn_ids))),
                evidence_quotes=tuple(dict.fromkeys((*old.evidence_quotes, *change.evidence_quotes))),
            )
        return tuple(merged)

    def _check_entry_identity(self) -> None:
        """核对条目标识唯一，且更正只指向本卡已有条目。

        Raises:
            ValueError: 标识重复，或更正目标不在本卡。
        """

        entries = self.collect_entries()
        ids = [item.entry_id for item in entries if item.entry_id is not None]
        if len(set(ids)) != len(ids):
            raise ValueError("卡片内条目标识重复。")
        # 进展和计划共用卡内标识，先收齐两类条目再核对更正目标。
        known = set(ids)
        for item in entries:
            target = item.corrects_entry_id
            if target is not None and target not in known:
                raise ValueError("更正必须指向本卡已有的条目。")

    def collect_entries(self) -> tuple[CardEntry, ...]:
        """返回全部条目，进展在前、计划在后。

        Returns:
            条目元组。
        """

        return (*self.events, *self.plans)

    def collect_visible_entries(self) -> tuple[CardEntry, ...]:
        """返回仍有效的条目；被更正的留在正文历史里。

        Returns:
            没有被任何条目更正过的条目。
        """

        # 只在展示时过滤被更正的条目，正文保留原记录供追溯。
        corrected = {
            item.corrects_entry_id for item in self.collect_entries() if item.corrects_entry_id
        }
        return tuple(item for item in self.collect_entries() if item.entry_id not in corrected)

    def fill_entry_ids(self) -> "EventCard":
        """给还没有标识的条目按首次写入位置补齐稳定标识。

        Returns:
            补齐标识后的新卡片；已有标识的不动。
        """

        return replace(
            self,
            events=tuple(
                item if item.entry_id else replace(
                    item, entry_id=self.build_entry_id("event", index),
                )
                for index, item in enumerate(self.events)
            ),
            plans=tuple(
                item if item.entry_id else replace(
                    item, entry_id=self.build_entry_id("plan", index),
                )
                for index, item in enumerate(self.plans)
            ),
        )

    def build_entry_id(self, kind: str, position: int) -> str:
        """按卡片、条目类型和写入位置生成稳定标识。

        Args:
            kind: 事件用 event，计划用 plan。
            position: 条目在该类型序列里的零基位置。

        Returns:
            重试和续写都能复用的条目标识。
        """

        return str(uuid5(NAMESPACE_URL, f"{self.card_id}:{kind}:{position}"))

    def render_index_text(self) -> str:
        """返回检索用的卡名与有效陈述文本。

        背景不进来：08.3a 决定是否在末尾追加。

        Returns:
            以卡名开头的多行文本。
        """

        return "\n".join(
            (self.name, *(item.statement for item in self.collect_visible_entries()))
        )

    def content_hash(self) -> str:
        """按卡名与有效条目算内容指纹。

        证据和来源不计入：只补证据不换指纹，索引不必重建。

        Returns:
            SHA-256 十六进制字符串。
        """

        body = {
            "name": self.name,
            "events": [item.collect_hash_fields(item.occurrence_time) for item in self.events],
            "plans": [item.collect_hash_fields(item.target_time) for item in self.plans],
        }
        encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的字典。

        Returns:
            与 ``from_stored`` 互逆的字典。
        """

        return {
            "card_id": self.card_id,
            "character_id": self.character_id,
            "name": self.name,
            "context": self.context,
            "forgetfulness": self.forgetfulness,
            "format_version": self.format_version,
            "events": [item.to_json() for item in self.events],
            "plans": [item.to_json() for item in self.plans],
        }

    @classmethod
    def from_stored(cls, value: object) -> "EventCard":
        """把库里存的卡片读回来。

        Args:
            value: 库里存的卡片 JSON。

        Returns:
            卡片。

        Raises:
            StoredPayloadError: 存下来的卡片无法按当前格式读取。
        """

        if not isinstance(value, dict):
            raise StoredPayloadError("存下来的事件卡片不是 JSON 对象。")
        try:
            unknown = set(value) - {
                "card_id", "character_id", "name", "events", "plans",
                "context", "forgetfulness", "format_version",
            }
            if unknown:
                raise ValueError("卡片包含协议外字段：" + "、".join(sorted(unknown)))
            events = value.get("events", [])
            plans = value.get("plans", [])
            if not isinstance(events, list) or not isinstance(plans, list):
                raise ValueError("卡片条目必须是数组。")
            return cls(
                card_id=value["card_id"],
                character_id=value["character_id"],
                name=value["name"],
                events=tuple(CardEvent.from_stored(item) for item in events),
                plans=tuple(CardPlan.from_stored(item) for item in plans),
                context=value.get("context"),
                forgetfulness=value.get("forgetfulness", 1),
                format_version=value.get("format_version", EVENT_CARD_FORMAT_VERSION),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise StoredPayloadError(f"存下来的事件卡片无法读取：{error}") from error

    def to_public_content(self, acquire_date: date) -> EventCardMemoryContent:
        """投影为对外公开的独立事件卡正文，排除被更正旧条目与内部证据。

        Args:
            acquire_date: 卡片对应的获知日期。

        Returns:
            不含内部来源回合与证据原话的公开事件卡正文。
        """
        corrected = {
            item.corrects_entry_id
            for item in (*self.events, *self.plans)
            if item.corrects_entry_id is not None
        }
        entries: list[EventCardEntryView] = []
        for event in self.events:
            if event.entry_id is not None and event.entry_id in corrected:
                continue
            entries.append(EventCardEntryView(
                entry_id=event.entry_id or "",
                kind="event",
                actor=event.actor.value,
                statement=event.statement,
                acquire_time=event.acquire_time,
                occurrence_time=event.occurrence_time,
            ))
        for plan in self.plans:
            if plan.entry_id is not None and plan.entry_id in corrected:
                continue
            entries.append(EventCardEntryView(
                entry_id=plan.entry_id or "",
                kind="plan",
                actor=plan.actor.value,
                statement=plan.statement,
                acquire_time=plan.acquire_time,
                target_time=plan.target_time,
            ))
        return EventCardMemoryContent(
            name=self.name,
            acquire_date=acquire_date,
            entries=tuple(entries),
        )


@dataclass(frozen=True)
class PublishedEventCard:
    """已发布的正式事件卡及其版本信息。

    Attributes:
        card_id: 正式事件卡标识。
        revision: 当前正式正文版本号。
        content_hash: 当前正文内容指纹。
        card: 正式事件卡正文对象。
        acquire_date: 卡片获知日期。
        state: 卡片生命周期状态（如 staged 或 linked）。
        linked_topic_id: 已归属的主题标识；独立卡片时为 None。
    """

    card_id: str
    revision: int
    content_hash: str
    card: EventCard
    acquire_date: date
    state: CardState = CardState.STAGED
    linked_topic_id: str | None = None


@dataclass(frozen=True)
class EventCardBaseline:
    """同日旧卡在生成时的基线快照，用于提交前检测编辑或仅补证变更。

    Attributes:
        card_id: 正式事件卡标识。
        revision: 读取基线时的正文版本号。
        content_hash: 读取基线时的正文内容指纹。
        entry_sources: 每条记录的 `(entry_id, source_turn_ids)` 元组序列。
    """

    card_id: str
    revision: int
    content_hash: str
    entry_sources: tuple[tuple[str, tuple[str, ...]], ...]

    @classmethod
    def from_published(cls, published: PublishedEventCard) -> "EventCardBaseline":
        """从正式事件卡提取版本号、内容指纹和每条记录的来源回合。

        Args:
            published: 已发布的正式事件卡及其版本信息。

        Returns:
            用于提交前检测编辑或仅补证变更的基线快照。
        """
        return cls(
            card_id=published.card_id,
            revision=published.revision,
            content_hash=published.content_hash,
            entry_sources=tuple(
                (entry.entry_id or "", entry.source_turn_ids)
                for entry in published.card.collect_entries()
            ),
        )

