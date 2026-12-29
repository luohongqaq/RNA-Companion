"""保存用户画像提取与审核的阶段进度。

各路草稿共用生成时的证据表。所有有效草稿都为空时，状态机直接结束任务，
跳过审核和发布。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Self

from shared.errors import StoredPayloadError

from ..job_progress import MemoryJobProgress
from .extraction import (
    UserProfileReviewSource,
    UserProfileExtraction,
    UserProfileSelectionNote,
)
from .review import UserProfileReviewResult


@dataclass(frozen=True)
class UserProfileJobProgress(MemoryJobProgress):
    """画像任务的阶段恢复点，审核快照记录本批覆盖的所有来源窗口。

    Attributes:
        review_source: 生成阶段保存的审核材料快照；尚未生成时为 None。
        drafts: 各路已通过校验的提取结果，保留空草稿以区分未执行和没有候选。
        selection_notes: 审核阶段保留的取舍说明元组。
        review_result: 已通过审核的底稿和待发布正文，None 表示尚未审核。
    """

    review_source: UserProfileReviewSource | None = None
    drafts: tuple[UserProfileExtraction, ...] = ()
    selection_notes: tuple[UserProfileSelectionNote, ...] = ()
    review_result: UserProfileReviewResult | None = None

    @property
    def has_candidates(self) -> bool:
        """从草稿判断是否进入审核，避免单独保存的标志和候选内容不一致。"""
        return any(draft.candidates for draft in self.drafts)

    @classmethod
    def from_json(cls, data: dict[str, object]) -> Self:
        """从任务结果字典恢复并校验用户画像任务进度。

        Args:
            data: 数据库任务行的进度字段字典。

        Returns:
            通过字段校验的 `UserProfileJobProgress`。

        Raises:
            StoredPayloadError: 进度结构、草稿列表或快照损坏。
        """
        cls.check_fields(data)
        try:
            raw_source = data.get("review_source")
            review_source = UserProfileReviewSource.from_json(raw_source) if isinstance(raw_source, dict) else None
            if raw_source is not None and review_source is None:
                raise ValueError("无效的画像审核快照")
            raw_drafts = data.get("drafts", [])
            if not isinstance(raw_drafts, list) or bool(review_source) != bool(raw_drafts):
                raise ValueError("生成快照和提取草稿必须同时存在")
            evidence_by_id = {}
            if review_source:
                evidence_by_id = {turn.turn_id: turn for turn in review_source.turn_evidences}
            drafts = tuple(UserProfileExtraction.from_json(draft, evidence_by_id) for draft in raw_drafts)
            raw_notes = data.get("selection_notes", [])
            if not isinstance(raw_notes, list):
                raise ValueError("selection_notes 必须为数组")
            notes = tuple(UserProfileSelectionNote.from_json(note) for note in raw_notes)
            raw_result = data.get("review_result")
            if raw_result is not None and (not isinstance(raw_result, dict) or not any(draft.candidates for draft in drafts)):
                raise ValueError("画像审核结果缺少有效提取材料")
            return cls(
                review_source=review_source,
                drafts=drafts,
                selection_notes=notes,
                review_result=UserProfileReviewResult.from_json(raw_result) if raw_result is not None else None,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StoredPayloadError("用户画像任务进度损坏") from exc

    def to_json(self) -> dict[str, object]:
        """序列化用户画像任务进度。

        Returns:
            可写入 `memory_jobs.result_json` 的进度字典。
        """
        result: dict[str, object] = {}
        if self.review_source is not None:
            result["review_source"] = self.review_source.to_json()
            result["drafts"] = [draft.to_json() for draft in self.drafts]
        if self.review_result is not None:
            result["review_result"] = self.review_result.to_json()
        if self.selection_notes:
            result["selection_notes"] = [
                {**asdict(note), "source_turn_ids": list(note.source_turn_ids)}
                for note in self.selection_notes
            ]
        return result
