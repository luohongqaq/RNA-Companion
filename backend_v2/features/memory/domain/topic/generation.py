"""定义主题整合的取材材料、四套编号表、申请变更与生成快照。

编号表只在本批生成和审核期间有效，后端据此将模型返回的整数编号还原为真实
主题、事件卡、条目和回合标识。审核快照不保存生成专用提示词，与 Daily/Event 对齐。
"""

from bisect import bisect_left
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from enum import StrEnum

from shared.llm_output import LlmOutputError

from ..event.delta import EventDelta
from .document import TopicDocument, TopicEntry
from ..event.retrieval import RelatedEventRecall, StoredEventCardRecord


MIN_TOPIC_DISTINCT_DAYS = 3


class TopicAction(StrEnum):
    """单份主题整合申请的操作方向。"""

    CREATE = "create"
    UPDATE = "update"


class TopicReviewDecision(StrEnum):
    """审核直接通过、局部纠正或整批退回的三种决定。"""

    PASS = "pass"
    CORRECT = "correct"
    REGENERATE = "regenerate"  # 归属错误或大面积遗漏，重新生成一次。


class TopicOperationKind(StrEnum):
    """主题申请中针对单条时间线记录的操作类型。"""

    MERGE_EVIDENCE = "merge_evidence"
    ADD = "add"  # 一个获知日内的一项独立进展。
    UPDATE = "update"  # 修订或纠正原事实，沿用条目标识和获知日。


@dataclass(frozen=True)
class PublishedTopic:
    """已发布的正式主题及其版本与召回池信息。

    Attributes:
        topic_id: 正式主题标识。
        revision: 当前正式正文版本号。
        content_hash: 当前正文内容指纹。
        document: 正式主题正文对象。
        pool: 主题所在的向量召回池名称。
    """

    topic_id: str
    revision: int
    content_hash: str
    document: TopicDocument
    pool: str = "hot"


@dataclass(frozen=True)
class TopicNumbering:
    """一次主题整合请求内的主题、事件卡、旧条目与回合四套整数编号表。

    Attributes:
        topic_ids: 候选主题标识元组（1-based 编号顺序）。
        card_ids: 本批事件卡与历史参考卡标识元组（1-based 编号顺序）。
        entry_ids: 已有主题时间线条目标识元组（1-based 编号顺序）。
        turn_ids: 允许引用的对话回合标识元组（1-based 编号顺序）。
    """

    topic_ids: tuple[str, ...] = ()
    card_ids: tuple[str, ...] = ()
    entry_ids: tuple[str, ...] = ()
    turn_ids: tuple[str, ...] = ()

    @classmethod
    def build(
        cls,
        *,
        topic_ids: Iterable[str] = (),
        card_ids: Iterable[str] = (),
        entry_ids: Iterable[str] = (),
        turn_ids: Iterable[str] = (),
    ) -> "TopicNumbering":
        """按出现顺序去重建立四套从 1 开始的编号表。

        Args:
            topic_ids: 候选主题标识序列。
            card_ids: 任务事件卡与历史参考卡标识序列。
            entry_ids: 已有主题时间线条目标识序列。
            turn_ids: 可引用的对话回合标识序列。

        Returns:
            四套标识均已去重保序的 TopicNumbering 实例。
        """
        return cls(
            topic_ids=tuple(dict.fromkeys(topic_ids)),
            card_ids=tuple(dict.fromkeys(card_ids)),
            entry_ids=tuple(dict.fromkeys(entry_ids)),
            turn_ids=tuple(dict.fromkeys(turn_ids)),
        )

    def topic_number(self, topic_id: str) -> int:
        """返回主题对应的整数编号。

        Args:
            topic_id: 真实主题标识。

        Returns:
            1-based 主题编号。
        """
        return self._number(self.topic_ids, topic_id, "主题")

    def topic_id(self, number: object) -> str:
        """按整数编号还原真实主题标识。

        Args:
            number: 模型输出的主题整数编号。

        Returns:
            对应的真实主题标识。
        """
        return self._resolve(self.topic_ids, number, "主题")

    def card_number(self, card_id: str) -> int:
        """返回事件卡对应的整数编号。

        Args:
            card_id: 真实事件卡标识。

        Returns:
            1-based 事件卡编号。
        """
        return self._number(self.card_ids, card_id, "事件卡")

    def card_id(self, number: object) -> str:
        """按整数编号还原真实事件卡标识。

        Args:
            number: 模型输出的事件卡整数编号。

        Returns:
            对应的真实事件卡标识。
        """
        return self._resolve(self.card_ids, number, "事件卡")

    def entry_number(self, entry_id: str) -> int:
        """返回旧主题条目对应的整数编号。

        Args:
            entry_id: 真实主题条目标识。

        Returns:
            1-based 条目编号。
        """
        return self._number(self.entry_ids, entry_id, "主题条目")

    def entry_id(self, number: object) -> str:
        """按整数编号还原真实主题条目标识。

        Args:
            number: 模型输出的条目整数编号。

        Returns:
            对应的真实主题条目标识。
        """
        return self._resolve(self.entry_ids, number, "主题条目")

    def turn_number(self, turn_id: str) -> int:
        """返回来源回合对应的整数编号。

        Args:
            turn_id: 真实回合标识。

        Returns:
            1-based 回合编号。
        """
        return self._number(self.turn_ids, turn_id, "回合")

    def turn_id(self, number: object) -> str:
        """按整数编号还原真实回合标识。

        Args:
            number: 模型输出的回合整数编号。

        Returns:
            对应的真实回合标识。
        """
        return self._resolve(self.turn_ids, number, "回合")

    @staticmethod
    def _number(items: tuple[str, ...], value: str, label: str) -> int:
        """查找标识在编号表中的 1-based 序号。

        Args:
            items: 有序标识元组。
            value: 待查找的真实标识。
            label: 出错提示使用的中文实体名称。

        Returns:
            从 1 开始的整数编号。

        Raises:
            ValueError: 标识不在本次材料范围内。
        """
        try:
            return items.index(value) + 1
        except ValueError as error:
            raise ValueError(f"{label} {value} 不在本次材料里。") from error

    @staticmethod
    def _resolve(items: tuple[str, ...], number: object, label: str) -> str:
        """校验模型返回的整数编号并还原真实标识。

        Args:
            items: 有序标识元组。
            number: 模型输出的编号值（严格要求 int，不接受 bool）。
            label: 出错提示使用的中文实体名称。

        Returns:
            还原后的真实标识。

        Raises:
            ValueError: 编号不是合法整数或超出当前编号表范围。
        """
        if type(number) is not int or not 1 <= number <= len(items):
            raise ValueError(f"{label}编号 {number!r} 无效或超出本次范围。")
        return items[number - 1]


@dataclass(frozen=True)
class TopicOperation:
    """主题整合申请中的一条具体操作记录。

    Attributes:
        kind: 操作类型（仅补证、新增或更新）。
        card_ids: 支撑本条操作的来源事件卡标识元组。
        source_turn_ids: 支撑本条操作的来源回合标识元组。
        target_entry_id: 补证或更新的旧条目标识；新增时为 None。
        entry: 新增或更新后的完整主题条目；仅补证时为 None。
    """

    kind: TopicOperationKind
    card_ids: tuple[str, ...]
    source_turn_ids: tuple[str, ...]
    target_entry_id: str | None = None
    entry: TopicEntry | None = None  # 仅补证时没有新正文。

    def to_json(self) -> dict[str, object]:
        """序列化操作记录供进度持久化。

        Returns:
            可写入任务进度快照的操作字典。
        """
        return {
            "kind": self.kind.value,
            "card_ids": list(self.card_ids),
            "source_turn_ids": list(self.source_turn_ids),
            "target_entry_id": self.target_entry_id,
            "entry": self.entry.to_json() if self.entry else None,
        }

    @classmethod
    def from_json(cls, data: dict[str, object]) -> "TopicOperation":
        """从进度快照恢复单条操作记录。

        Args:
            data: 持久化进度中的单条操作字典。

        Returns:
            还原后的 TopicOperation 实例。
        """
        return cls(
            kind=TopicOperationKind(str(data["kind"])),
            card_ids=tuple(data["card_ids"]),  # type: ignore[arg-type]
            source_turn_ids=tuple(data["source_turn_ids"]),  # type: ignore[arg-type]
            target_entry_id=data.get("target_entry_id"),  # type: ignore[arg-type]
            entry=TopicEntry.from_stored(data["entry"]) if data["entry"] is not None else None,
        )


@dataclass(frozen=True)
class TopicTimeline:
    """合并后的时间线及每项操作对应的永久标识，供现状引用还原。

    Attributes:
        entries: 合并并按获知日稳定排序后的完整时间线条目元组。
        operations: 已回填永久条目标识的操作记录元组。
    """

    entries: tuple[TopicEntry, ...]
    operations: tuple[TopicOperation, ...]

    @classmethod
    def merge(
        cls, topic_id: str, original: tuple[TopicEntry, ...], operations: tuple[TopicOperation, ...],
        turn_quotes: dict[str, tuple[str, ...]],
    ) -> "TopicTimeline":
        """按真实条目标识应用变更，再按获知日稳定排序。

        Args:
            topic_id: 新建或更新的主题标识。
            original: 完整底稿，包含模型未看到的历史。新建时为空。
            operations: 已解析的操作，每个旧目标最多出现一次。
            turn_quotes: 本批来源回合对应的证据原话，供补证使用。

        Returns:
            同日保序的完整候选和按提交顺序回填永久标识的操作。
        """
        entries_by_id = {entry.entry_id: entry for entry in original}
        applied_operations = []
        next_index = len(original)
        for operation in operations:
            target = operation.target_entry_id
            if operation.kind is TopicOperationKind.ADD:
                # 旧记录可能存在序号空洞，避开仍在使用的标识。
                target = TopicDocument.build_entry_id(topic_id, next_index)
                while target in entries_by_id:
                    next_index += 1
                    target = TopicDocument.build_entry_id(topic_id, next_index)
                next_index += 1
                assert operation.entry is not None
                # 只有新增条目需要给操作回填永久标识。
                new_entry = replace(operation.entry, entry_id=target)
                entries_by_id[target] = new_entry
                operation = replace(operation, entry=new_entry)
            elif operation.kind is TopicOperationKind.UPDATE:
                # 解析时已从旧条目生成完整更新稿，直接按原标识替换。
                assert operation.entry is not None and target is not None
                entries_by_id[target] = operation.entry
            else:
                assert target is not None
                old = entries_by_id[target]
                turns = operation.source_turn_ids
                quotes = [quote for turn in turns for quote in turn_quotes[turn]]
                entries_by_id[target] = replace(
                    old, source_turn_ids=tuple(dict.fromkeys((*old.source_turn_ids, *turns))),
                    evidence_quotes=tuple(dict.fromkeys((*old.evidence_quotes, *quotes))),
                )
            applied_operations.append(operation)

        # 先记录操作对应的永久标识，排序后引用仍指向同一条记录。
        ordered = sorted(entries_by_id.values(), key=lambda entry: entry.acquire_time)
        return cls(tuple(ordered), tuple(applied_operations))


@dataclass(frozen=True)
class TopicApplication:
    """一份通过解析、校验并合并后的主题建档或更新申请。

    Attributes:
        action: 申请操作方向（新建或更新）。
        target_topic_id: 更新目标的主题标识；新建时为 None。
        card_ids: 本申请采纳的事件卡标识元组。
        operations: 本申请包含的全部时间线操作元组。
        discussion_turn_ids: 本申请涉及的讨论回合标识元组。
        reason: 建档或归并理由说明。
        document: 合并后的候选主题正文对象。
        is_evidence_only: 是否仅为现有条目补充来源证据而未改动正文。
    """

    action: TopicAction
    target_topic_id: str | None
    card_ids: tuple[str, ...]
    operations: tuple[TopicOperation, ...]
    discussion_turn_ids: tuple[str, ...]
    reason: str
    document: TopicDocument
    is_evidence_only: bool = False

    def to_json(self) -> dict[str, object]:
        """序列化主题申请供审核与发布阶段复用。

        Returns:
            包含申请元数据、操作列表与候选主题正文的字典。
        """
        return {
            "action": self.action.value,
            "target_topic_id": self.target_topic_id,
            "card_ids": list(self.card_ids),
            "operations": [item.to_json() for item in self.operations],
            "discussion_turn_ids": list(self.discussion_turn_ids),
            "reason": self.reason,
            "document": self.document.to_json(),
            "is_evidence_only": self.is_evidence_only,
        }

    @classmethod
    def from_json(cls, data: dict[str, object]) -> "TopicApplication":
        """从任务进度快照恢复单份主题申请。

        Args:
            data: 持久化进度中的单份申请字典。

        Returns:
            还原后的 TopicApplication 实例。
        """
        return cls(
            action=TopicAction(str(data["action"])),
            target_topic_id=data.get("target_topic_id"),  # type: ignore[arg-type]
            card_ids=tuple(data["card_ids"]),  # type: ignore[arg-type]
            operations=tuple(TopicOperation.from_json(item) for item in data["operations"]),  # type: ignore[arg-type]
            discussion_turn_ids=tuple(data["discussion_turn_ids"]),  # type: ignore[arg-type]
            reason=str(data["reason"]),
            document=TopicDocument.from_stored(data["document"]),
            is_evidence_only=bool(data.get("is_evidence_only", False)),
        )


@dataclass(frozen=True)
class TopicInput:
    """一次 Topic 整合任务所需的全部取材结果。

    Attributes:
        character_id: 角色标识。
        user_appellation: 角色称呼用户的方式。
        deltas: 本批待处理的事件增量元组。
        batch_event_cards: 本批涉及的正式事件卡记录元组。
        recalled_event_groups: 每张事件卡召回的历史暂存卡分组元组。
        related_topic_ids_by_card: 每张事件卡关联到的候选主题 ID 映射。
        related_topics: 主题标识到已发布正式主题对象的映射。
        min_distinct_days: 新建主题所需的最小不同获知日天数门槛。
    """

    character_id: str
    user_appellation: str
    deltas: tuple[EventDelta, ...]
    batch_event_cards: tuple[StoredEventCardRecord, ...]
    recalled_event_groups: tuple[RelatedEventRecall, ...]
    related_topic_ids_by_card: dict[str, tuple[str, ...]]
    related_topics: dict[str, PublishedTopic]
    min_distinct_days: int = MIN_TOPIC_DISTINCT_DAYS

    def select_topic_entries(self, topic: PublishedTopic) -> tuple[TopicEntry, ...]:
        """按主题在本批的用途选取时间线，保留原正文顺序。

        Args:
            topic: 已绑定或召回的正式主题。

        Returns:
            近期七个获知日与关联卡日期邻域的并集。仅绑定时不附近期背景。
        """
        # 每次调用只为一个 Topic 挑选要展示的旧正文。一张本批卡可以召回多个候选主题。
        # 例如 A 召回读书会，B 召回旅行。处理读书会时，只用 A 及其相关历史卡的日期。
        linked_cards = [card for card in self.batch_event_cards if card.linked_topic_id == topic.topic_id]
        linked_card_ids = {card.card_id for card in linked_cards}
        # 从“每张本批卡对应哪些主题”反查“哪些本批卡对应当前主题”。
        batch_card_ids_for_topic = {
            card_id for card_id, topic_ids in self.related_topic_ids_by_card.items()
            if topic.topic_id in topic_ids
        } | linked_card_ids
        unlinked_card_ids = batch_card_ids_for_topic - linked_card_ids
        doc = topic.document
        visible = doc.collect_visible_entries()
        # 普通召回需要最近七个获知日来判断是不是同一件事。仅绑定更新时已知归属，
        # 可以省下近期背景，但仍要展示现状依据和本次明确涉及的旧条目。
        recent = doc.collect_generation_entries() if unlinked_card_ids or not linked_card_ids else ()
        selected_topic_dates = {entry.acquire_time for entry in recent}
        required_entry_ids = set()
        if linked_cards:
            required_entry_ids.update(doc.current_state.source_entry_ids)
            required_entry_ids.update(self._find_correction_targets(doc, linked_cards))

        # 事件卡的获知日用来定位，最终展示的是主题时间线已有的记录日。
        # 已绑定卡只查待处理增量的获知日，未绑定卡则要比对卡内所有有效事件和计划。
        event_dates_to_check = {delta.acquire_date for delta in self.deltas if delta.card_id in linked_card_ids}
        for record in self.batch_event_cards:
            if record.card_id in unlinked_card_ids:
                event_dates_to_check.update(entry.acquire_time for entry in record.card.collect_visible_entries())

        # 历史暂存卡也可能在本批被采用。先展示它当时的主题记录供模型查重，
        # 不代表这张历史卡已经归入当前主题。无关本批卡召回的历史不参与选日。
        for recall in self.recalled_event_groups:
            if recall.source_card_id not in batch_card_ids_for_topic:
                continue
            for match in recall.historical_event_cards:
                historical_card = match.record.card
                event_dates_to_check.update(entry.acquire_time for entry in historical_card.collect_visible_entries())

        # 同日可以有多条事件和计划。先在去重后的日期上定位，最后按日期取回整日正文。
        topic_dates = sorted({entry.acquire_time for entry in visible})
        # 近期起点只算一次，后补的历史日期不能扩大近期范围，误跳过其他历史卡。
        recent_start = min(selected_topic_dates, default=None)
        for event_date in event_dates_to_check:
            if recent_start and event_date >= recent_start:
                continue
            # 二分返回首个不早于事件获知日的位置。晚于末日时返回列表长度，不能直接取下标。
            index = bisect_left(topic_dates, event_date)
            if index < len(topic_dates) and topic_dates[index] == event_date:
                # 时间线当天已有记录，展示整日供模型比对，避免重复新增同一事实。
                selected_topic_dates.add(event_date)
            else:
                # 例如 5 日落在 3 日与 6 日之间，取这两日。超出首尾时只取存在的一侧。
                selected_topic_dates.update(topic_dates[max(0, index - 1):index + 1])
        return tuple(
            entry for entry in visible
            if entry.acquire_time in selected_topic_dates or entry.entry_id in required_entry_ids
        )

    def _find_correction_targets(
        self, document: TopicDocument, linked_cards: list[StoredEventCardRecord],
    ) -> set[str]:
        """从本次更正涉及的旧事件卡条目查找对应的主题记录。

        Args:
            document: 绑定卡共同指向的正式主题正文。
            linked_cards: 需要更新该主题的本批事件卡。

        Returns:
            同获知日、来源回合重叠且匹配唯一的有效条目标识。匹配有歧义时不猜测。
        """
        targets = set()
        visible = document.collect_visible_entries()
        for card in linked_cards:
            changed = {
                eid for delta in self.deltas if delta.card_id == card.card_id
                for eid in delta.changes.get("changed_entry_ids", ())
            }
            entries = card.card.collect_entries()
            corrected = {e.corrects_entry_id for e in entries if e.entry_id in changed and e.corrects_entry_id}
            for old in entries:
                if old.entry_id not in corrected:
                    continue
                matches = [
                    item.entry_id for item in visible
                    if item.acquire_time == old.acquire_time and item.entry_id
                    and not set(old.source_turn_ids).isdisjoint(item.source_turn_ids)
                ]
                if len(matches) == 1:
                    targets.add(matches[0])
        return targets


@dataclass(frozen=True)
class TopicReviewSource:
    """可持久化的 Topic 审核快照，不含生成专用提示词。

    Attributes:
        payload: 生成请求时发给模型的结构化材料副本。
        character_id: 角色标识。
        user_appellation: 生成时使用的用户称呼。
        delta_ids: 本批固定的待结算事件增量标识元组。
        card_ids: 本批固定的待处理事件卡标识元组。
        numbering: 主题、事件卡、旧条目与回合的四套编号表。
        base_topics: 生成时读取的基础正式主题基线元组。
        min_distinct_days: 新建主题的最小不同获知日门槛。
        delta_ids_by_card: 每张事件卡对应的增量标识元组映射。
        card_revisions: 读取时每张事件卡的正文版本号映射。
        linked_topics: 已绑定事件卡 ID 到目标主题 ID 的映射。
    """

    payload: dict[str, object]
    character_id: str
    user_appellation: str
    delta_ids: tuple[str, ...]
    card_ids: tuple[str, ...]
    numbering: TopicNumbering
    base_topics: tuple[PublishedTopic, ...] = ()
    min_distinct_days: int = MIN_TOPIC_DISTINCT_DAYS
    delta_ids_by_card: dict[str, tuple[str, ...]] = field(default_factory=dict)
    card_revisions: dict[str, int] = field(default_factory=dict)
    linked_topics: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> dict[str, object]:
        """序列化审核快照，供审核与发布复核基础主题版本。

        Returns:
            不含生成提示词、含编号表与基础主题基线的快照字典。
        """
        return {
            "payload": deepcopy(self.payload),
            "character_id": self.character_id,
            "user_appellation": self.user_appellation,
            "delta_ids": list(self.delta_ids),
            "card_ids": list(self.card_ids),
            "numbering": {field_name: list(ordered_ids) for field_name, ordered_ids in asdict(self.numbering).items()},
            "base_topics": [
                {
                    "revision": item.revision,
                    "content_hash": item.content_hash,
                    "pool": item.pool,
                    "document": item.document.to_json(),
                }
                for item in self.base_topics
            ],
            "min_distinct_days": self.min_distinct_days,
            "delta_ids_by_card": {card_id: list(delta_ids) for card_id, delta_ids in self.delta_ids_by_card.items()},
            "card_revisions": self.card_revisions,
            "linked_topics": self.linked_topics,
        }

    @classmethod
    def from_json(cls, data: dict[str, object]) -> "TopicReviewSource":
        """从任务进度恢复 Topic 审核快照。

        Args:
            data: 任务进度 JSON 中的 review_source 字典。

        Returns:
            还原后的 TopicReviewSource 实例。
        """
        topics = []
        for item in data["base_topics"]:  # type: ignore[union-attr]
            doc = TopicDocument.from_stored(item["document"])
            topics.append(PublishedTopic(
                topic_id=doc.topic_id,
                revision=item["revision"],
                content_hash=item["content_hash"],
                document=doc,
                pool=item.get("pool", "hot"),
            ))
        return cls(
            payload=deepcopy(data["payload"]),  # type: ignore[arg-type]
            character_id=str(data["character_id"]),
            user_appellation=str(data.get("user_appellation", "")),
            delta_ids=tuple(data["delta_ids"]),  # type: ignore[arg-type]
            card_ids=tuple(data["card_ids"]),  # type: ignore[arg-type]
            numbering=TopicNumbering.build(**data["numbering"]),  # type: ignore[arg-type]
            base_topics=tuple(topics),
            min_distinct_days=int(data.get("min_distinct_days", MIN_TOPIC_DISTINCT_DAYS)),
            card_revisions=dict(data.get("card_revisions", {})),
            linked_topics=dict(data.get("linked_topics", {})),
            delta_ids_by_card={
                card_id: tuple(delta_ids) for card_id, delta_ids in data.get("delta_ids_by_card", {}).items()
            },
        )


@dataclass(frozen=True)
class TopicSourceReferences:
    """保存本次模型编号表及按真实标识查询的证据，供请求构造和输出校验共用。

    Attributes:
        numbering: 本次请求的四套整数编号表。
        entries_by_topic: 每个候选主题本次展示给模型的旧条目标识映射。
        card_turn_ids: 每张事件卡允许引用的来源回合集合映射。
        turn_dates: 每个来源回合对应的本地获知日期映射。
        turn_quotes: 每个来源回合对应的证据原话元组映射。
    """

    numbering: TopicNumbering
    entries_by_topic: dict[str, tuple[TopicEntry, ...]]
    card_turn_ids: dict[str, frozenset[str]]
    turn_dates: dict[str, date]
    turn_quotes: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class TopicGenerationRequest:
    """内存态的 Topic 生成请求，带提示词、编号表与来源映射。

    Attributes:
        system_prompt: 渲染后的系统提示词。
        payload: 发给模型的结构化输入材料字典。
        character_id: 角色标识。
        user_appellation: 角色称呼用户的方式。
        delta_ids: 本批固定的事件增量标识元组。
        card_ids: 本批固定的事件卡标识元组。
        references: 编号表及按真实标识查询的证据引用集合。
        linked_topics: 已绑定本批事件卡 ID 到所属主题 ID 的映射。
        related_topics: 本次候选正式主题对象映射。
        delta_ids_by_card: 每张事件卡对应的待处理增量标识映射。
        min_distinct_days: 新建主题的最小不同获知日门槛。
        card_revisions: 本批每张事件卡读取时的正文版本号映射。
    """

    system_prompt: str
    payload: dict[str, object]
    character_id: str
    user_appellation: str
    delta_ids: tuple[str, ...]
    card_ids: tuple[str, ...]
    references: TopicSourceReferences
    linked_topics: dict[str, str]  # 只包含已绑定卡，历史暂存卡不能代替本批卡。
    related_topics: dict[str, PublishedTopic]
    delta_ids_by_card: dict[str, tuple[str, ...]]
    min_distinct_days: int = MIN_TOPIC_DISTINCT_DAYS
    card_revisions: dict[str, int] = field(default_factory=dict)

    def review_source(self) -> TopicReviewSource:
        """提取不含生成提示词的可持久化审核快照。

        Returns:
            供审核与发布阶段恢复使用的 TopicReviewSource。
        """
        return TopicReviewSource(
            payload=deepcopy(self.payload),
            character_id=self.character_id,
            user_appellation=self.user_appellation,
            delta_ids=self.delta_ids,
            card_ids=self.card_ids,
            numbering=self.references.numbering,
            base_topics=tuple(self.related_topics.values()),
            min_distinct_days=self.min_distinct_days,
            delta_ids_by_card=self.delta_ids_by_card,
            card_revisions=self.card_revisions,
            linked_topics=self.linked_topics,
        )


@dataclass(frozen=True)
class TopicGenerationResult:
    """一次 Topic 批次解析并合并后的完整结果。

    Attributes:
        applications: 本批生成的建档或更新申请元组。
        pending_card_ids: 决定继续暂存、暂不归入主题的事件卡标识元组。
        assessed_delta_ids: 经本批评估确认无需归并或已处理的增量标识元组。
    """

    applications: tuple[TopicApplication, ...]
    pending_card_ids: tuple[str, ...]
    assessed_delta_ids: tuple[str, ...]


class TopicOutputError(LlmOutputError):
    """Topic 模型输出不满足协议、门槛、编号或合并校验。"""
