"""保存事件提取的原始请求、有效草稿和审核后的事件卡片。

生成提交后只重试审核。审核提交后由索引和激活阶段使用卡片与变更摘要，
空数组表示已审核但没有卡片变更，区别于尚未审核的 None。
"""

from dataclasses import asdict, dataclass, field, replace
from datetime import date
from typing import Self

from shared.errors import StoredPayloadError

from ..job_progress import MemoryJobProgress
from .card import EventCard
from .delta import EventDeltaKind
from .extraction import EventCardResult, EventExtractionResult, EventSelectionDecision, EventSelectionNote
from .generation import EventReviewSource


@dataclass(frozen=True)
class EventJobProgress(MemoryJobProgress):
    """同一获知日的生成和审核恢复点，每张结果卡携带自己的变更摘要。

    Attributes:
        cards: 审核合稿后的候选事件卡及变更摘要元组；尚未审核时为 None。
        acquire_date: 本次任务归属的获知日期；尚未记录时为 None。
        review_source: 生成阶段保存的审核材料与底稿快照。
        candidates: 生成阶段产出的原始草稿 JSON 字符串元组。
        selection_notes: 审核合稿保留的素材取舍说明元组。
        candidate_revisions: 已落库的候选文档 ID 到正文版本号的映射。
    """

    cards: tuple[EventCardResult, ...] | None = None
    acquire_date: date | None = None
    review_source: EventReviewSource | None = None
    candidates: tuple[str, ...] = ()
    selection_notes: tuple[EventSelectionNote, ...] = ()
    candidate_revisions: dict[str, int] = field(default_factory=dict)

    def candidate_ids(self) -> tuple[str, ...]:
        """列出本批需要新建正文版本的文档标识。"""
        return tuple(item.card.card_id for item in self.cards or ()
                     if item.delta_kind in (EventDeltaKind.CREATE, EventDeltaKind.UPDATE))

    def should_wake_topic_polling(self) -> bool:
        """只有新建、续写或补证产生实际增量时才通知主题登记。"""
        return any(card.delta_kind is not None for card in self.cards or ())

    def with_review(self, result: EventExtractionResult) -> Self:
        """把审核合稿的结果和原始材料放进同一个恢复点。

        Args:
            result: 唯一一次与正式底稿合并的结果。

        Returns:
            可交给索引阶段的完整任务进度。
        """
        return replace(self, cards=result.cards, selection_notes=result.selection_notes)

    @classmethod
    def from_json(cls, data: dict[str, object]) -> Self:
        """恢复事件进度。

        Args:
            data: 事件任务的过程字段。

        Returns:
            已校验的事件进度。

        Raises:
            StoredPayloadError: 卡片数组、正文或获知日损坏。
        """
        cls.check_fields(data)
        cards = data.get("cards", None)
        if cards is not None and not isinstance(cards, list):
            raise StoredPayloadError("事件候选必须是数组")
        raw_date = data.get("acquire_date")
        acquire_date = None
        if raw_date is not None:
            if not isinstance(raw_date, str):
                raise StoredPayloadError("事件获知日必须是日期字符串")
            try:
                acquire_date = date.fromisoformat(raw_date)
            except ValueError as exc:
                raise StoredPayloadError("事件获知日格式无效") from exc
        try:
            review_source = EventReviewSource.from_json(data["review_source"]) if "review_source" in data else None
            candidates = data.get("candidates", [])
            if not isinstance(candidates, list) or not all(isinstance(c, str) and c.strip() for c in candidates):
                raise ValueError("无效的事件草稿")
            if review_source and (review_source.acquire_date != acquire_date or not candidates):
                raise ValueError("生成快照与事件任务不匹配")
            return cls(
                candidate_revisions=cls.read_candidate_revisions(data),
                cards=None if cards is None else tuple(
                    EventCardResult(
                        card=EventCard.from_stored(item["card"]),
                        delta_kind=EventDeltaKind(item["delta_kind"]) if item["delta_kind"] is not None else None,
                        changed_entry_ids=tuple(item["changed_entry_ids"]),
                    )
                    for item in cards
                ),
                acquire_date=acquire_date, review_source=review_source, candidates=tuple(candidates),
                selection_notes=tuple(
                    EventSelectionNote(item["item"], EventSelectionDecision(item["decision"]),
                                       item["reason"], tuple(item["source_turn_ids"]))
                    for item in data.get("selection_notes", [])
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StoredPayloadError("事件生成或审核快照无效") from exc

    def to_json(self) -> dict[str, object]:
        """序列化事件提取进度。

        Returns:
            包含候选事件卡片和获知日的进度字典。
        """
        result: dict[str, object] = {
            "cards": None if self.cards is None else [
                {"card": item.card.to_json(), "delta_kind": item.delta_kind,
                 "changed_entry_ids": list(item.changed_entry_ids)}
                for item in self.cards
            ],
        }
        if self.candidate_revisions:
            result["candidate_revisions"] = dict(self.candidate_revisions)
        if self.acquire_date is not None:
            result["acquire_date"] = self.acquire_date.isoformat()
        if self.review_source is not None:
            result["review_source"] = self.review_source.to_json()
            result["candidates"] = list(self.candidates)
        if self.selection_notes:
            result["selection_notes"] = [
                {**asdict(note), "source_turn_ids": list(note.source_turn_ids)} for note in self.selection_notes
            ]
        return result
