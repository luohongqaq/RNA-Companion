"""构造事件卡和主题的向量索引分区与确定性点标识。

只为新建或正文升版的事件卡生成索引切片，仅补证或仅调整淡忘属性时跳过。
点标识绑定角色、卡片、正文版本、分区键与编码模型版本，确保重试幂等且不覆盖旧版点。
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid5

from shared.errors import StoredPayloadError

from .event.card import CardEvent, EventCard, PublishedEventCard
from .event.delta import EventDeltaKind
from .event.extraction import EventCardResult


# 向量点命名空间，独立于正文 ID，保证同一版本重试命中同一个 Qdrant 点。
INDEX_POINT_NAMESPACE = UUID("6f2a9c31-8d4b-4e7a-b5c6-9a1d3f8e2b47")


def version_key(document_id: str, revision: int) -> str:
    """将文档标识与版本号组合成同版所有向量点共享的过滤键。"""
    return f"{document_id}:{revision}"


def _text_hash(text: str) -> str:
    """计算索引分区文本的 SHA-256 指纹。

    Args:
        text: 送入编码模型的分区文本。

    Returns:
        十六进制 SHA-256 摘要。
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IndexSection:
    """单张卡片切出的一个稠密向量分区。

    Attributes:
        section_key: 文档内唯一的向量分区键。
        section_family: 分区类别（如 card_name、card_entry、topic_entry 等）。
        text: 送入向量编码模型的文本内容。
        text_hash: 文本内容的 SHA-256 摘要。
        acquire_time: 条目对应的获知日期；文档级分区时为 None。
        entry_kind: 条目类型（event 或 plan）；文档级分区时为 None。
        entry_ids: 该分区关联的正式条目标识元组。
        occurrence_days: 发生日序号。正文只取自身日期，卡名可对应多个事件。
    """

    section_key: str
    section_family: str
    text: str
    text_hash: str
    acquire_time: date | None = None
    entry_kind: str | None = None
    entry_ids: tuple[str, ...] = ()
    occurrence_days: tuple[int, ...] = ()


def _entry_sections(name: str, family: str, entries) -> list[IndexSection]:
    """每条有效陈述独立编码，保留获知日供召回时恢复日块。

    Args:
        name: 卡片或主题名称。
        family: 独立事件或主题条目的分区类型。
        entries: 逐条提供类型和正文条目的迭代器。

    Returns:
        每条非空陈述对应的向量材料。
    """
    sections = []
    for position, (kind, entry) in enumerate(entries):
        body = entry.statement.strip()
        if not body:
            continue
        day = entry.acquire_time
        label = "事件" if kind == "event" else "计划"
        text = f"{name}｜获知日 {day.isoformat()}｜{label}\n{body}"
        # 查询卡可能尚未分配永久编号，位置只用于该次临时分区。
        key = f"entry:{kind}:{entry.entry_id}" if entry.entry_id else f"draft:{position}"
        # 计划的目标日期不等于事件已经发生的日期。
        occurrence_days = ()
        if kind == "event" and entry.occurrence_time is not None:
            occurrence_days = (entry.occurrence_time.toordinal(),)
        sections.append(IndexSection(
            key, family, text, _text_hash(text), day, kind,
            (entry.entry_id,) if entry.entry_id else (),
            occurrence_days=occurrence_days,
        ))
    return sections


@dataclass(frozen=True)
class EventIndexDocument:
    """待写入向量库的单张事件卡版本快照及全部索引分区。

    Attributes:
        card_id: 正式事件卡标识。
        character_id: 卡片所属角色标识。
        name: 事件卡名称。
        acquire_date: 卡片获知日期。
        revision: 对应的事件卡正文版本号。
        content_hash: 事件卡正文内容指纹。
        sections: 切分出的名称与逐条陈述向量分区元组。
    """

    card_id: str
    character_id: str
    name: str
    acquire_date: date
    revision: int
    content_hash: str
    sections: tuple[IndexSection, ...] = ()

    @classmethod
    def from_card(
        cls,
        card: EventCard,
        *,
        acquire_date: date,
        revision: int,
    ) -> "EventIndexDocument":
        """从正式或候选事件卡切出名称点与逐条陈述的正文点。

        Args:
            card: 已校验的事件卡正文。
            acquire_date: 卡片所属获知日。
            revision: 本次即将发布的正文版本号。

        Returns:
            包含全部待编码分区的索引文档。
        """
        visible = card.collect_visible_entries()
        visible_events = tuple(item for item in visible if isinstance(item, CardEvent))
        visible_plans = tuple(item for item in visible if not isinstance(item, CardEvent))

        sections: list[IndexSection] = [
            IndexSection(
                section_key="card_name",
                section_family="card_name",
                text=card.name,
                text_hash=_text_hash(card.name),
                occurrence_days=tuple(
                    event.occurrence_time.toordinal() for event in visible_events
                    if event.occurrence_time is not None
                ),
            )
        ]
        sections.extend(_entry_sections(card.name, "card_entry", (
            (kind, row) for kind, rows in (("event", visible_events), ("plan", visible_plans)) for row in rows
        )))

        return cls(
            card_id=card.card_id,
            character_id=card.character_id,
            name=card.name,
            acquire_date=acquire_date,
            revision=revision,
            content_hash=card.content_hash(),
            sections=tuple(sections),
        )

    def point_id(self, section_key: str, model_version: str) -> str:
        """为指定分区和编码模型版本生成稳定的 Qdrant 点标识。

        Args:
            section_key: 名称或条目分区键。
            model_version: 编码模型与维度版本标识。

        Returns:
            UUID5 字符串点标识。
        """
        identity = [self.character_id, "event", self.card_id, self.revision, self.content_hash, section_key, model_version]
        return str(uuid5(INDEX_POINT_NAMESPACE, json.dumps(identity, ensure_ascii=False)))

    def payload_for(self, section: IndexSection, model_version: str) -> dict[str, object]:
        """构造供 Qdrant 预过滤和回表定位使用的轻量元数据。

        Args:
            section: 当前写入的索引分区。
            model_version: 编码模型与维度版本标识。

        Returns:
            不含冗余正文的检索定位元数据字典。
        """
        payload: dict[str, object] = {
            "character_id": self.character_id,
            "kind": "event",
            "card_id": self.card_id,
            "entry_ids": list(section.entry_ids),
            "acquire_date": self.acquire_date.isoformat(),
            "acquire_day": self.acquire_date.toordinal(),
            "occurrence_day": list(section.occurrence_days),
            "revision": self.revision,
            "content_hash": self.content_hash,
            "section_key": section.section_key,
            "section_family": section.section_family,
            "text_hash": section.text_hash,
            "model_version": model_version,
            "version_key": version_key(self.card_id, self.revision),
        }
        if section.acquire_time is not None:
            payload["acquire_time"] = section.acquire_time.isoformat()
        if section.entry_kind is not None:
            payload["entry_kind"] = section.entry_kind
        return payload

    @classmethod
    def build_batch(
        cls,
        results: tuple[EventCardResult, ...],
        same_day_cards: tuple[PublishedEventCard, ...],
        acquire_date: date,
        revisions: Mapping[str, int],
    ) -> tuple["EventIndexDocument", ...]:
        """从审核结果筛出需要写入向量的事件卡并使用已保留的版本号。

        仅 CREATE 与 UPDATE 需要写入新版本向量；EVIDENCE_ONLY 与仅修改淡忘属性跳过。

        Args:
            results: 审核合稿产出的事件卡结果及变更摘要。
            same_day_cards: 生成快照中的同日正式卡，用于核对续写基线。
            acquire_date: 本次任务的获知日。
            revisions: 索引前已持久化的候选版本清单。

        Returns:
            需要写入向量库的索引文档元组。

        Raises:
            StoredPayloadError: 续写卡缺少对应的同日原卡基线。
        """
        by_id = {item.card_id: item for item in same_day_cards}
        documents: list[EventIndexDocument] = []
        for item in results:
            if item.delta_kind not in (EventDeltaKind.CREATE, EventDeltaKind.UPDATE):
                continue
            target_revision = revisions.get(item.card.card_id)
            if target_revision is None:
                raise StoredPayloadError("事件卡缺少候选版本号")
            if item.delta_kind is EventDeltaKind.UPDATE:
                base = by_id.get(item.card.card_id)
                if base is None or target_revision == base.revision:
                    raise StoredPayloadError("续写事件卡缺少底稿或候选版本与底稿相同")
            documents.append(
                cls.from_card(
                    item.card, acquire_date=acquire_date, revision=target_revision,
                )
            )
        return tuple(documents)
