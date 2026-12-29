"""保存主题从取材到发布的一份任务进度。

登记时不占用卡片。生成阶段固定增量、证据与候选。审核保存返工次数或通过依据，
分段布局随候选正文一起恢复。只有后续激活事务才能结算已审核的增量。
"""

from dataclasses import dataclass, field
from typing import Self

from shared.errors import StoredPayloadError

from ..job_progress import MemoryJobProgress
from .generation import TopicApplication, TopicNumbering, TopicReviewSource


@dataclass(frozen=True)
class TopicJobProgress(MemoryJobProgress):
    """单批主题整合任务的进度与固定增量快照。

    Attributes:
        pending_card_ids: 决定继续暂存、暂不归入主题的事件卡标识元组。
        delta_ids: 本批固定的待结算事件增量标识元组。
        card_ids: 本批固定的事件卡标识元组。
        assessed_delta_ids: 经审核确认暂不归并的事件增量标识元组。
        review_source: 生成阶段保存的审核快照与基础主题基线。
        applications: 已生成的主题建档或更新申请元组。
        review_feedback: 审核要求整批返工时记录的反馈意见。
        regeneration_count: 已执行的整批返工重生成次数（0 或 1）。
        review_summary: 审核通过或局部修正后记录的审核依据说明。
        candidate_revisions: 已落库的候选主题 ID 到正文版本号映射。
    """

    pending_card_ids: tuple[str, ...] = ()
    delta_ids: tuple[str, ...] = ()
    card_ids: tuple[str, ...] = ()
    # 经审核确认暂不归并的增量。不能从模型返回的未决编号直接推断。
    assessed_delta_ids: tuple[str, ...] = ()
    review_source: TopicReviewSource | None = None
    applications: tuple[TopicApplication, ...] = ()
    review_feedback: str = ""  # 仅审核要求整批返工时存在。
    regeneration_count: int = 0
    review_summary: str = ""  # 通过或局部修正后记录审核依据。
    candidate_revisions: dict[str, int] = field(default_factory=dict)

    def candidate_ids(self) -> tuple[str, ...]:
        """列出本批需要新建正文版本的文档标识。"""
        return tuple(app.document.topic_id for app in self.applications)

    def should_wake_topic_polling(self) -> bool:
        """结算完成后检查同角色是否还有积压。

        Returns:
            本任务固定了待结算增量时返回 True，提示唤醒下一轮主题轮询。
        """
        return bool(self.delta_ids)

    @classmethod
    def from_json(cls, data: dict[str, object]) -> Self:
        """恢复固定增量清单和暂不整合的真实事件卡标识。

        Args:
            data: 主题批次任务的过程字段。

        Returns:
            已校验的当前批次进度。

        Raises:
            StoredPayloadError: 取材清单或暂存卡标识无效。
        """
        legacy = "pending" in data and "pending_card_ids" not in data
        if legacy:
            data = data.copy()
            numbers = data.pop("pending")
            if not isinstance(numbers, list):
                raise StoredPayloadError("旧版暂存事件卡编号无效")
        cls.check_fields(data)
        if (type(data.get("regeneration_count", 0)) is not int or data.get("regeneration_count", 0) not in (0, 1)
                or not all(isinstance(data.get(key, ""), str) for key in ("review_summary", "review_feedback"))):
            raise StoredPayloadError("主题审核进度无效")

        delta_ids = data.get("delta_ids", [])
        if not isinstance(delta_ids, list) or any(not isinstance(item, str) or not item.strip() for item in delta_ids):
            raise StoredPayloadError("主题批次增量清单无效")

        card_ids = data.get("card_ids", [])
        if not isinstance(card_ids, list) or any(not isinstance(item, str) or not item.strip() for item in card_ids):
            raise StoredPayloadError("主题批次卡片清单无效")

        if bool(delta_ids) != bool(card_ids):
            raise StoredPayloadError("主题取材的增量与卡片清单必须同时提供")
        assessed = data.get("assessed_delta_ids", [])
        if not isinstance(assessed, list) or any(item not in delta_ids for item in assessed):
            raise StoredPayloadError("主题评估结果超出取材范围")

        try:
            review_source = (
                TopicReviewSource.from_json(data["review_source"])
                if "review_source" in data and data["review_source"] is not None else None
            )
            # 旧快照沿用当次请求的顺序，更早没有快照的任务按批次顺序编号。
            pending = data.get("pending_card_ids", [])
            if legacy:
                numbering = review_source.numbering if review_source else TopicNumbering(card_ids=tuple(card_ids))
                pending = [numbering.card_id(number) for number in numbers]
            raw_apps = data.get("applications", [])
            if not isinstance(raw_apps, list):
                raise ValueError("主题申请列表必须是数组")
            applications = tuple(TopicApplication.from_json(item) for item in raw_apps)
        except (KeyError, TypeError, ValueError) as exc:
            raise StoredPayloadError("主题生成或审核快照无效") from exc

        if (not isinstance(pending, list) or any(cid not in card_ids for cid in pending)
                or len(set(pending)) != len(pending)):
            raise StoredPayloadError("暂存事件卡重复或超出本批范围")
        return cls(
            candidate_revisions=cls.read_candidate_revisions(data),
            pending_card_ids=tuple(pending),
            delta_ids=tuple(delta_ids),
            card_ids=tuple(card_ids),
            assessed_delta_ids=tuple(assessed),
            review_source=review_source,
            applications=applications,
            review_feedback=data.get("review_feedback", ""),
            regeneration_count=data.get("regeneration_count", 0),
            review_summary=data.get("review_summary", ""),
        )

    def to_json(self) -> dict[str, object]:
        """序列化主题批次进度。

        Returns:
            包含固定批次信息及暂存事件卡真实标识的进度字典。
        """
        result: dict[str, object] = {"pending_card_ids": list(self.pending_card_ids)}
        if self.candidate_revisions:
            result["candidate_revisions"] = dict(self.candidate_revisions)
        if self.delta_ids:
            result["delta_ids"] = list(self.delta_ids)
            result["card_ids"] = list(self.card_ids)
        if self.assessed_delta_ids:
            result["assessed_delta_ids"] = list(self.assessed_delta_ids)
        if self.review_source is not None:
            result["review_source"] = self.review_source.to_json()
        if self.applications:
            result["applications"] = [item.to_json() for item in self.applications]
        if self.review_feedback:
            result["review_feedback"] = self.review_feedback
        if self.regeneration_count:
            result["regeneration_count"] = self.regeneration_count
        if self.review_summary:
            result["review_summary"] = self.review_summary
        return result
