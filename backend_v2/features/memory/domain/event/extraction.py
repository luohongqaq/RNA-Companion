"""定义事件提取与审核共用的输出，并将审核合稿应用到同日卡。

解析器把模型输出转换成变更提议。生成器只在审核合稿后执行合并，
得到候选卡和相对底稿的变更摘要，正式发布与增量登记交给仓储。
"""

from dataclasses import dataclass
from enum import StrEnum

from shared.llm_output import LlmOutputError

from .card import CardEvent, CardPlan, EventCard
from .delta import EventDeltaKind
from .generation import EventGenerationRequest


class EventOutputError(LlmOutputError):
    """事件模型输出不满足协议、编号或合并校验。"""


class EventSelectionDecision(StrEnum):
    """模型对一项材料的取舍。"""

    KEEP = "keep"
    ATTACH = "attach"  # 并入已有事项。
    EXCLUDE = "exclude"


@dataclass(frozen=True)
class EventSelectionNote:
    """模型给出的简短取舍说明，保留在提取结果中，不进入正式卡正文。

    Attributes:
        item: 被评估的原始事项简述。
        decision: 取舍结论，取值为 keep、attach 或 exclude。
        reason: 作出该取舍结论的简短理由。
        source_turn_ids: 该事项依据的真实回合标识元组。
    """

    item: str
    decision: EventSelectionDecision
    reason: str
    source_turn_ids: tuple[str, ...]


@dataclass(frozen=True)
class EventCardResult:
    """单张事件卡合并后的结果及相对原卡的变更摘要。

    仅修改淡忘属性时保留候选卡，delta_kind 为 None，供 Topic 处理的条目为空。

    Attributes:
        card: 已分配稳定条目标识的候选事件卡。
        delta_kind: 相对同日底稿的增量类型；仅调整淡忘属性时为 None。
        changed_entry_ids: 本次新增或发生变化的条目标识元组。
    """

    card: EventCard
    delta_kind: EventDeltaKind | None
    changed_entry_ids: tuple[str, ...]

    @classmethod
    def from_card(cls, card: EventCard, base: EventCard | None) -> "EventCardResult | None":
        """对比完整条目识别实际变化，再用正文哈希区分补证和正文更新。

        Args:
            card: 已分配稳定条目标识的结果卡。
            base: 同日原卡，新建时为空。

        Returns:
            候选卡及其条目变更摘要。条目和淡忘属性都未变化时返回 None。
        """
        originals = {entry.entry_id: entry for entry in base.collect_entries()} if base else {}
        changed = tuple(
            entry.entry_id for entry in card.collect_entries()
            if entry.entry_id is not None and originals.get(entry.entry_id) != entry
        )
        if base is None:
            kind = EventDeltaKind.CREATE
        elif not changed:
            if card.forgetfulness == base.forgetfulness:
                return None
            # 淡忘属性只影响卡片的保留策略，不产生正文或证据增量。
            kind = None
        elif card.content_hash() == base.content_hash():
            kind = EventDeltaKind.EVIDENCE_ONLY
        else:
            kind = EventDeltaKind.UPDATE
        return cls(card, kind, changed)


@dataclass(frozen=True)
class EventExtractionResult:
    """一次事件提取解析与合并后的完整结果。

    Attributes:
        cards: 本次新建或更新的候选事件卡结果元组。
        selection_notes: 模型记录的素材取舍说明元组。
    """

    cards: tuple[EventCardResult, ...]
    selection_notes: tuple[EventSelectionNote, ...] = ()


@dataclass(frozen=True)
class EventCardChange:
    """一张卡的修改提议，旧条目只携带本次引用的证据。

    Attributes:
        base: 要续写的同日正式事件卡；新建卡片时为 None。
        name: 事件卡名称。
        event_changes: 本次新增或补证的事件条目变更元组。
        plan_changes: 本次新增或更新的计划条目变更元组。
        forgetfulness: 卡片淡忘程度评分。
    """

    base: EventCard | None
    name: str
    event_changes: tuple[CardEvent, ...]
    plan_changes: tuple[CardPlan, ...]
    forgetfulness: int


@dataclass(frozen=True)
class EventExtraction:
    """已通过协议校验、尚未合并到同日底稿的一批变更。

    Attributes:
        card_changes: 针对各张卡片的变更提议元组。
        selection_notes: 模型记录的素材取舍说明元组。
    """

    card_changes: tuple[EventCardChange, ...]
    selection_notes: tuple[EventSelectionNote, ...]

    def apply_to_base_cards(self, request: EventGenerationRequest) -> EventExtractionResult:
        """将审核后的变更应用到同日底稿，返回新建或更新的候选卡。

        审核模型已整合多份草稿。这里仅在内存中建卡或续写，保留正式底稿供提交前复核。

        Args:
            request: 本次生成的角色、日期和来源窗口，用于创建稳定标识。

        Returns:
            供生成器保存的完整卡片、变更摘要与取舍说明。

        Raises:
            EventOutputError: 变更违反卡片合并规则，需要模型纠正。
        """
        results = []
        for index, change in enumerate(self.card_changes):
            base = change.base
            try:
                if base is None:
                    card = EventCard.create(
                        character_id=request.character_id, acquire_date=request.acquire_date,
                        source_window_ids=request.source_window_ids, index=index, name=change.name,
                        events=change.event_changes, plans=change.plan_changes, forgetfulness=change.forgetfulness,
                    )
                else:
                    card = base.apply_changes(change.event_changes, change.plan_changes, change.forgetfulness)
            except ValueError as error:
                raise EventOutputError(f"event_cards[{index}]：{error}") from error
            result = EventCardResult.from_card(card, base)
            if result is not None:
                results.append(result)
        return EventExtractionResult(tuple(results), self.selection_notes)
