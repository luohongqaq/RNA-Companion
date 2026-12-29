"""定义长期记忆主题（Topic）的正文、身份边界、现状与时间线条目。

主题按获知日组织跨天事件与长期计划，保留被更正旧条目的历史关系和分段描述。
内容指纹不包含来源回合与原话，使仅补证不触发正文升版。不碰数据库、不调模型。
"""

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from uuid import NAMESPACE_URL, uuid5

from contracts.memory import (
    TopicCurrentStateView, TopicEntryView, TopicMemoryContent, TopicSegmentView,
)
from shared.errors import StoredPayloadError

from ..event.card import CardActor


TOPIC_FORMAT_VERSION = 1
TOPIC_GENERATION_DAYS = 7  # 按不同获知日计数，同日事件和计划共用一个名额。


class TopicEntryKind(StrEnum):
    """主题时间线条目的类型。"""

    EVENT = "event"  # 已发生的事实、进展、决定或结果。
    PLAN = "plan"  # 跨时间仍需兑现的长期打算。


class TopicPlanResolution(StrEnum):
    """主题中长期计划的当前履约状态。"""

    OPEN = "open"
    DONE = "done"
    DROPPED = "dropped"


@dataclass(frozen=True)
class TopicIdentity:
    """界定主题范围的身份说明及支撑来源。

    Attributes:
        description: 概括该主题核心范围的定位说明正文。
        source_turn_ids: 支撑该身份定位的去重来源回合标识元组。
        evidence_quotes: 支撑该身份定位的非空证据原话元组。
    """

    description: str
    source_turn_ids: tuple[str, ...]
    evidence_quotes: tuple[str, ...]

    def __post_init__(self) -> None:
        """校验主题说明非空且附带有效去重来源与原话。

        Raises:
            ValueError: 身份说明为空、来源回合无效或重复、或原话为空。
        """
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("主题身份说明必须是非空文本。")
        if (
            not self.source_turn_ids
            or any(not isinstance(item, str) or not item for item in self.source_turn_ids)
            or len(self.source_turn_ids) != len(set(self.source_turn_ids))
        ):
            raise ValueError("主题身份说明必须引用至少一条不重复的回合。")
        if not self.evidence_quotes or any(
            not isinstance(item, str) or not item.strip() for item in self.evidence_quotes
        ):
            raise ValueError("主题身份说明必须附至少一条非空原话。")

    def to_json(self) -> dict[str, object]:
        """返回可入库的身份说明字典。

        Returns:
            包含 description、source_turn_ids 和 evidence_quotes 的字典。
        """
        return {
            "description": self.description,
            "source_turn_ids": list(self.source_turn_ids),
            "evidence_quotes": list(self.evidence_quotes),
        }

    @classmethod
    def from_stored(cls, value: object) -> "TopicIdentity":
        """从存量 JSON 恢复主题身份说明。

        Args:
            value: 从数据库读取的身份说明 JSON 对象。

        Returns:
            通过字段与内容校验的 TopicIdentity 实例。

        Raises:
            ValueError: 结构不是字典或包含协议外字段。
        """
        if not isinstance(value, dict):
            raise ValueError("主题身份说明必须是对象。")
        unknown = set(value) - {"description", "source_turn_ids", "evidence_quotes"}
        if unknown:
            raise ValueError("主题身份说明包含协议外字段：" + "、".join(sorted(unknown)))
        return cls(
            description=value["description"],
            source_turn_ids=tuple(value["source_turn_ids"]),
            evidence_quotes=tuple(value["evidence_quotes"]),
        )


@dataclass(frozen=True)
class TopicCurrentState:
    """截至最新有效证据的主题现状及其引用的时间线条目。

    Attributes:
        text: 截至当前最新证据的现状概括正文。
        source_entry_ids: 支撑该现状的去重有效条目标识元组。
    """

    text: str
    source_entry_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        """校验现状文本非空且至少引用一条不重复的条目。

        Raises:
            ValueError: 现状文本为空或引用的条目列表为空、含空串或重复。
        """
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("主题现状必须是非空文本。")
        if (
            not self.source_entry_ids
            or any(not isinstance(item, str) or not item for item in self.source_entry_ids)
            or len(self.source_entry_ids) != len(set(self.source_entry_ids))
        ):
            raise ValueError("主题现状必须引用至少一条不重复的条目。")

    def to_json(self) -> dict[str, object]:
        """返回可入库的主题现状字典。

        Returns:
            包含 text 和 source_entry_ids 的字典。
        """
        return {
            "text": self.text,
            "source_entry_ids": list(self.source_entry_ids),
        }

    @classmethod
    def from_stored(cls, value: object) -> "TopicCurrentState":
        """从存量 JSON 恢复主题现状。

        Args:
            value: 从数据库读取的主题现状 JSON 对象。

        Returns:
            通过校验的 TopicCurrentState 实例。

        Raises:
            ValueError: 结构不是字典或包含协议外字段。
        """
        if not isinstance(value, dict):
            raise ValueError("主题现状必须是对象。")
        unknown = set(value) - {"text", "source_entry_ids"}
        if unknown:
            raise ValueError("主题现状包含协议外字段：" + "、".join(sorted(unknown)))
        return cls(
            text=value["text"],
            source_entry_ids=tuple(value["source_entry_ids"]),
        )


@dataclass(frozen=True, kw_only=True)
class TopicEntry:
    """主题时间线中的单条事件或长期计划。

    Attributes:
        kind: 条目类型，取值为 event 或 plan。
        actor: 行为主体，取值为 user、assistant 或 other。
        statement: 事实或计划陈述正文。
        acquire_time: 获知该条目的本地日期。
        source_turn_ids: 支撑该条目的去重来源回合标识元组。
        evidence_quotes: 支撑该条目的非空证据原话元组。
        occurrence_time: 事件实际发生日期；非事件或未明确时为 None。
        target_time: 计划目标日期；非计划或未明确时为 None。
        resolution: 计划履约状态（open/done/dropped）；事件条目为 None。
        entry_id: 稳定条目标识；尚未填充时为 None。
        corrects_entry_id: 本条目所更正的旧条目标识；非更正时为 None。
    """

    kind: TopicEntryKind
    actor: CardActor
    statement: str
    acquire_time: date
    source_turn_ids: tuple[str, ...]
    evidence_quotes: tuple[str, ...]
    occurrence_time: date | None = None
    target_time: date | None = None
    resolution: TopicPlanResolution | None = None
    entry_id: str | None = None
    corrects_entry_id: str | None = None

    def __post_init__(self) -> None:
        """校验条目类型、时间字段、计划状态、来源与更正关系。

        Raises:
            ValueError: 类型、主体、日期、计划状态、来源或更正目标不合约束。
        """
        if not isinstance(self.kind, TopicEntryKind):
            raise ValueError("主题条目类型必须是 event 或 plan。")
        if not isinstance(self.actor, CardActor):
            raise ValueError("主题条目主体必须是 user、assistant 或 other。")
        if not isinstance(self.statement, str) or not self.statement.strip():
            raise ValueError("主题条目陈述必须是非空文本。")
        if type(self.acquire_time) is not date:
            raise ValueError("主题条目获知日必须是日期。")
        if self.occurrence_time is not None and type(self.occurrence_time) is not date:
            raise ValueError("发生日必须是日期或 null。")
        if self.target_time is not None and type(self.target_time) is not date:
            raise ValueError("目标日必须是日期或 null。")
        if self.kind is TopicEntryKind.EVENT:
            if self.target_time is not None:
                raise ValueError("事件条目的 target_time 必须为 null。")
            if self.resolution is not None:
                raise ValueError("事件条目不能填写计划状态 resolution。")
        else:
            if self.occurrence_time is not None:
                raise ValueError("计划条目的 occurrence_time 必须为 null。")
            if not isinstance(self.resolution, TopicPlanResolution):
                raise ValueError("计划条目必须包含有效的 resolution（open/done/dropped）。")
        if (
            not self.source_turn_ids
            or any(not isinstance(item, str) or not item for item in self.source_turn_ids)
            or len(self.source_turn_ids) != len(set(self.source_turn_ids))
        ):
            raise ValueError("主题条目必须引用至少一条不重复的回合。")
        if not self.evidence_quotes or any(
            not isinstance(item, str) or not item.strip() for item in self.evidence_quotes
        ):
            raise ValueError("主题条目必须附至少一条非空原话。")
        if self.corrects_entry_id is not None and self.corrects_entry_id == self.entry_id:
            raise ValueError("主题条目不能更正自己。")

    def collect_hash_fields(self) -> tuple[object, ...]:
        """返回参与内容指纹的字段，排除来源回合与证据原话。

        Returns:
            仅含语义字段的元组，使纯补证不改变内容指纹。
        """
        return (
            self.entry_id,
            self.kind.value,
            self.actor.value,
            self.statement,
            self.acquire_time.isoformat(),
            self.occurrence_time.isoformat() if self.occurrence_time is not None else None,
            self.target_time.isoformat() if self.target_time is not None else None,
            self.resolution.value if self.resolution is not None else None,
            self.corrects_entry_id,
        )

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的主题条目字典。

        Returns:
            包含条目全部字段的可序列化字典。
        """
        return {
            "entry_id": self.entry_id,
            "kind": self.kind.value,
            "actor": self.actor.value,
            "statement": self.statement,
            "acquire_time": self.acquire_time.isoformat(),
            "occurrence_time": self.occurrence_time.isoformat() if self.occurrence_time is not None else None,
            "target_time": self.target_time.isoformat() if self.target_time is not None else None,
            "resolution": self.resolution.value if self.resolution is not None else None,
            "source_turn_ids": list(self.source_turn_ids),
            "evidence_quotes": list(self.evidence_quotes),
            "corrects_entry_id": self.corrects_entry_id,
        }

    @classmethod
    def from_stored(cls, value: object) -> "TopicEntry":
        """从存量 JSON 恢复单条主题时间线记录。

        Args:
            value: 从数据库读取的单条时间线 JSON 对象。

        Returns:
            通过完整字段校验的 TopicEntry 实例。

        Raises:
            ValueError: 结构非法、存在协议外字段或字段取值不合法。
        """
        if not isinstance(value, dict):
            raise ValueError("主题条目必须是对象。")
        allowed = {
            "entry_id", "kind", "actor", "statement", "acquire_time",
            "occurrence_time", "target_time", "resolution",
            "source_turn_ids", "evidence_quotes", "corrects_entry_id",
        }
        unknown = set(value) - allowed
        if unknown:
            raise ValueError("主题条目包含协议外字段：" + "、".join(sorted(unknown)))
        kind = TopicEntryKind(value["kind"])
        raw_occ = value.get("occurrence_time")
        raw_tgt = value.get("target_time")
        raw_res = value.get("resolution")
        return cls(
            entry_id=value.get("entry_id"),
            kind=kind,
            actor=CardActor(value["actor"]),
            statement=value["statement"],
            acquire_time=date.fromisoformat(value["acquire_time"]),
            occurrence_time=date.fromisoformat(raw_occ) if raw_occ else None,
            target_time=date.fromisoformat(raw_tgt) if raw_tgt else None,
            resolution=TopicPlanResolution(raw_res) if raw_res is not None else None,
            source_turn_ids=tuple(value["source_turn_ids"]),
            evidence_quotes=tuple(value["evidence_quotes"]),
            corrects_entry_id=value.get("corrects_entry_id"),
        )


@dataclass(frozen=True)
class TopicSegment:
    """保存阶段切点及局部描述，开放尾段沿用整题现状。

    Attributes:
        cut_end_date: 封存阶段的截止获知日期（含当天）；开放尾段为 None。
        segment_title: 阶段标题。
        topic_identity: 该阶段下主题的核心定位描述。
        current_state: 封存阶段的局部现状；开放尾段或未单独生成时为 None。
        hidden: 历史条目被更正清空后是否隐藏该段（仅保留边界占位）。
    """

    cut_end_date: date | None
    segment_title: str
    topic_identity: str
    current_state: TopicCurrentState | None = None
    hidden: bool = False  # 历史被更正后为空的封存段只保留边界。

    def to_json(self) -> dict:
        """返回含真实依据标识的分段快照。"""
        return {
            "cut_end_date": self.cut_end_date.isoformat() if self.cut_end_date else None,
            "segment_title": self.segment_title, "topic_identity": self.topic_identity,
            "current_state": self.current_state.to_json() if self.current_state else None,
            "hidden": self.hidden,
        }

    @classmethod
    def from_stored(cls, data: dict) -> "TopicSegment":
        """恢复切点和封存段现状。

        Args:
            data: 单段持久化数据。

        Returns:
            带日期边界的段描述。
        """
        return cls(
            date.fromisoformat(data["cut_end_date"]) if data["cut_end_date"] else None,
            data["segment_title"], data["topic_identity"],
            TopicCurrentState.from_stored(data["current_state"]) if data["current_state"] else None,
            data.get("hidden", False),
        )


@dataclass(frozen=True, kw_only=True)
class TopicDocument:
    """一篇完整的长期记忆主题正文。

    Attributes:
        topic_id: 主题唯一标识。
        character_id: 主题所属角色标识。
        name: 主题稳定名称。
        identity: 界定主题范围的身份说明及来源。
        current_state: 整篇主题的当前现状视图。
        entries: 主题全部时间线条目元组（含已被更正的旧条目）。
        format_version: 正文存储格式版本号。
        segments: 主题的阶段切分定义元组。
    """

    topic_id: str
    character_id: str
    name: str
    identity: TopicIdentity
    current_state: TopicCurrentState
    entries: tuple[TopicEntry, ...]
    format_version: int = TOPIC_FORMAT_VERSION
    segments: tuple[TopicSegment, ...] = ()

    def __post_init__(self) -> None:
        """校验主题名称、条目唯一性、更正目标与现状引用。

        Raises:
            ValueError: 标识或名称为空、条目为空或重复、更正或现状引用越界。
        """
        if not isinstance(self.topic_id, str) or not self.topic_id.strip():
            raise ValueError("主题标识必须是非空文本。")
        if not isinstance(self.character_id, str) or not self.character_id.strip():
            raise ValueError("角色标识必须是非空文本。")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("主题名称必须是非空文本。")
        if not self.entries:
            raise ValueError("主题必须至少包含一条时间线记录。")
        ids = [item.entry_id for item in self.entries if item.entry_id is not None]
        if len(set(ids)) != len(ids):
            raise ValueError("主题内条目标识重复。")
        known = set(ids)
        for item in self.entries:
            if item.corrects_entry_id is not None and item.corrects_entry_id not in known:
                raise ValueError("主题更正目标必须指向本主题已有条目。")
        if known and not set(self.current_state.source_entry_ids) <= known:
            raise ValueError("主题现状引用的条目必须属于本主题。")

    @staticmethod
    def build_topic_id(character_id: str, seed_card_ids: tuple[str, ...], name: str) -> str:
        """根据角色、实际采用的事件卡和名称生成主题标识。

        Args:
            character_id: 所属角色标识。
            seed_card_ids: 建档采用的事件卡标识列表。
            name: 主题稳定名称。

        Returns:
            与事件卡提交顺序无关的稳定主题标识。
        """
        seed = json.dumps(["topic", character_id, sorted(seed_card_ids), name], ensure_ascii=False)
        return str(uuid5(NAMESPACE_URL, seed))

    @staticmethod
    def build_entry_id(topic_id: str, position: int) -> str:
        """按主题标识和追加顺序生成稳定的条目标识。

        Args:
            topic_id: 所属主题标识。
            position: 条目在时间线中的 0-based 追加序号。

        Returns:
            基于 UUID5 生成的确定性条目标识。
        """
        return str(uuid5(NAMESPACE_URL, f"{topic_id}:entry:{position}"))

    def fill_entry_ids(self) -> "TopicDocument":
        """为尚未分配标识的条目按当前位置补齐稳定标识。

        Returns:
            所有条目均带确定性 entry_id 的主题正文副本。
        """
        return replace(
            self,
            entries=tuple(
                item if item.entry_id else replace(item, entry_id=self.build_entry_id(self.topic_id, index))
                for index, item in enumerate(self.entries)
            ),
        )

    def collect_visible_entries(self) -> tuple[TopicEntry, ...]:
        """返回仍有效的时间线条目，过滤已被更正的旧条目。

        Returns:
            剔除已被 corrects_entry_id 覆盖的旧条目后的有效时间线元组。
        """
        corrected = {item.corrects_entry_id for item in self.entries if item.corrects_entry_id}
        return tuple(item for item in self.entries if item.entry_id not in corrected)

    def collect_generation_entries(self) -> tuple[TopicEntry, ...]:
        """选取最近有记录的获知日供模型生成，不裁剪正式时间线。

        Returns:
            过滤被更正的条目后，最近 7 个获知日内的事件和计划，保持正文顺序。
        """
        entries = self.collect_visible_entries()
        days = sorted({entry.acquire_time for entry in entries})
        recent_days = set(days[-TOPIC_GENERATION_DAYS:])
        return tuple(entry for entry in entries if entry.acquire_time in recent_days)

    def content_hash(self) -> str:
        """计算主题正文内容指纹，仅补证不改变指纹。

        Returns:
            正文语义字段的 SHA-256 十六进制摘要。
        """
        body = {
            "name": self.name,
            "identity": self.identity.description,
            "current_state": {
                "text": self.current_state.text,
                "source_entry_ids": list(self.current_state.source_entry_ids),
            },
            "entries": [item.collect_hash_fields() for item in self.entries],
        }
        encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的主题正文字典。

        Returns:
            可写入 memory_document_versions 的完整主题 JSON 字典。
        """
        return {
            "topic_id": self.topic_id,
            "character_id": self.character_id,
            "name": self.name,
            "identity": self.identity.to_json(),
            "current_state": self.current_state.to_json(),
            "entries": [item.to_json() for item in self.entries],
            "format_version": self.format_version,
            "segments": [segment.to_json() for segment in self.segments],
        }

    @classmethod
    def from_stored(cls, value: object) -> "TopicDocument":
        """从数据库存量 JSON 恢复并校验主题正文。

        Args:
            value: 从版本表读取的主题正文 JSON 对象。

        Returns:
            通过一致性校验的 TopicDocument 实例。

        Raises:
            StoredPayloadError: 存量数据不是合法对象、缺少必填字段或内容损坏。
        """
        if not isinstance(value, dict):
            raise StoredPayloadError("存下来的主题正文不是 JSON 对象。")
        try:
            unknown = set(value) - {
                "topic_id", "character_id", "name", "identity",
                "current_state", "entries", "format_version", "segments",
            }
            if unknown:
                raise ValueError("主题正文包含协议外字段：" + "、".join(sorted(unknown)))
            raw_entries = value.get("entries")
            if not isinstance(raw_entries, list):
                raise ValueError("主题条目必须是数组。")
            return cls(
                topic_id=value["topic_id"],
                character_id=value["character_id"],
                name=value["name"],
                identity=TopicIdentity.from_stored(value["identity"]),
                current_state=TopicCurrentState.from_stored(value["current_state"]),
                entries=tuple(TopicEntry.from_stored(item) for item in raw_entries),
                format_version=value.get("format_version", TOPIC_FORMAT_VERSION),
                segments=tuple(TopicSegment.from_stored(item) for item in value.get("segments", [])),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise StoredPayloadError(f"存下来的主题正文无法读取：{error}") from error

    def to_public_content(self) -> TopicMemoryContent:
        """投影为对外公开的主题正文，仅保留有效可见条目与可见分段。

        Returns:
            不含内部来源回合与证据原话的公开主题正文。
        """
        return TopicMemoryContent(
            topic=self.name,
            topic_identity=self.identity.description,
            current_state=TopicCurrentStateView(
                text=self.current_state.text,
                source_entry_ids=self.current_state.source_entry_ids,
            ),
            entries=tuple(
                TopicEntryView(
                    entry_id=entry.entry_id or "",
                    kind=entry.kind.value,
                    actor=entry.actor.value,
                    statement=entry.statement,
                    acquire_time=entry.acquire_time,
                    occurrence_time=entry.occurrence_time,
                    target_time=entry.target_time,
                    resolution=entry.resolution.value if entry.resolution else None,
                )
                for entry in self.collect_visible_entries()
            ),
            segments=tuple(
                TopicSegmentView(
                    cut_end_date=seg.cut_end_date,
                    segment_title=seg.segment_title,
                    topic_identity=seg.topic_identity,
                    current_state=(
                        TopicCurrentStateView(
                            text=seg.current_state.text,
                            source_entry_ids=seg.current_state.source_entry_ids,
                        )
                        if seg.current_state is not None else None
                    ),
                )
                for seg in self.segments
                if not seg.hidden
            ),
        )
