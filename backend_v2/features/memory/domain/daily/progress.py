"""管理日记任务的归属日、候选、审核材料和正式底稿引用。

领取时还原正文与编号表，阶段间直接传递业务对象。正式底稿引用用于核对续写
基准，审核材料用于恢复生成时的证据，二者随同一份候选提交。
"""

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import date
from typing import Self

from shared.errors import StoredPayloadError

from ..job_progress import MemoryJobProgress
from ..json_reading import JsonReader
from .document import DailyDocument
from .generation import DailyReviewInput, DailyReviewSource
from .review import DailyReviewIssue


@dataclass(frozen=True)
class DailyRevisionRef:
    """续写时读取的正式日记版本。

    Attributes:
        document_id: 正式日记文档标识。
        revision: 读取时的正文版本号。
        content_hash: 读取时的正文内容指纹。
    """

    document_id: str
    revision: int
    content_hash: str

    @classmethod
    def from_json(cls, value: object) -> Self:
        """核对正式底稿的标识、版本和正文哈希。

        Args:
            value: 已保存的底稿引用。

        Returns:
            可与正式版本比较的引用。
        """
        reader = JsonReader(StoredPayloadError)
        ref = reader.read_entry(value, "日记底稿", {"document_id", "revision", "content_hash"})
        revision = ref["revision"]
        if type(revision) is not int or revision < 1:
            raise StoredPayloadError("日记底稿版本无效")
        return cls(reader.read_text(ref["document_id"], "底稿标识"), revision,
                   reader.read_text(ref["content_hash"], "底稿哈希"))


@dataclass(frozen=True)
class DailyJobProgress(MemoryJobProgress):
    """日记任务从登记到发布的过程数据。

    Attributes:
        memory_date: 本次日记任务归属的本地日期。
        candidate: 当前已生成的候选日记正文；尚未生成时为 None。
        review_source: 与候选配套保存的生成材料快照与回合编号表。
        base_daily_ref: 续写时读取的正式日记底稿版本引用；首次生成时为 None。
        review_issues: 最近一次审核留下的问题意见元组。
        review_summary: 最近一次审核摘要说明；未审核或通过时为 None。
        revision_count: 已提交的返工修改次数，模型调用失败不计入。
    """

    memory_date: date
    candidate: DailyDocument | None = None
    review_source: DailyReviewSource | None = None
    base_daily_ref: DailyRevisionRef | None = None
    review_issues: tuple[DailyReviewIssue, ...] = ()
    review_summary: str | None = None
    revision_count: int = 0  # 只统计已提交的返工，模型调用失败不计入。

    @classmethod
    def from_json(cls, data: dict[str, object]) -> Self:
        """恢复归属日和已提交的生成结果。

        Args:
            data: 当前版本的日记进度字段。

        Returns:
            日记生成或审核可以直接使用的进度。

        Raises:
            StoredPayloadError: 日期缺失或已保存的生成结果不完整。
        """
        cls.check_fields(data)
        reader = JsonReader(StoredPayloadError)
        day = reader.read_optional_date(data.get("memory_date"), "归属日")
        if day is None:
            raise StoredPayloadError("日记任务缺少归属日")
        candidate = data.get("candidate", None)
        source = data.get("review_source", None)
        ref = data.get("base_daily_ref", None)
        issues = tuple(DailyReviewIssue.from_json(item) for item in reader.read_entries(data, "review_issues"))
        summary = data.get("review_summary")
        count = data.get("revision_count", 0)
        if type(count) is not int or count < 0:
            raise StoredPayloadError("日记修改次数无效")
        if summary is not None:
            summary = reader.read_text(summary, "日记审核摘要")
        if (issues and not summary) or (summary and source is None):
            raise StoredPayloadError("日记返工记录无效")
        # 早期任务只保存了候选。允许后续阶段读回，进入审核时再检查证据是否齐全。
        if candidate is None and source is not None:
            raise StoredPayloadError("日记审核材料缺少对应候选")
        return cls(
            memory_date=day,
            candidate=DailyDocument.from_stored(candidate) if candidate is not None else None,
            review_source=DailyReviewSource.from_json(source) if source is not None else None,
            base_daily_ref=DailyRevisionRef.from_json(ref) if ref is not None else None,
            review_issues=issues, review_summary=summary, revision_count=count,
        )

    def to_json(self) -> dict[str, object]:
        """序列化日记任务进度，模型用量由仓储另外保留。

        Returns:
            包含归属日、候选、审核材料、底稿引用和已有返工记录的字典。
        """
        return {
            "memory_date": self.memory_date.isoformat(),
            "candidate": self.candidate.to_json() if self.candidate else None,
            "review_source": self.review_source.to_json() if self.review_source else None,
            "base_daily_ref": asdict(self.base_daily_ref) if self.base_daily_ref else None,
            **({"review_issues": [issue.to_json() for issue in self.review_issues]} if self.review_issues else {}),
            **({"review_summary": self.review_summary} if self.review_summary else {}),
            **({"revision_count": self.revision_count} if self.revision_count else {}),
        }

    def get_candidate(self) -> DailyDocument:
        """核对候选与生成快照的内部一致性，发布时由仓储复核实际窗口范围。

        Returns:
            已校验的候选日记。

        Raises:
            StoredPayloadError: 候选缺失或引用与生成材料不匹配。
        """
        candidate, source = self.candidate, self.review_source
        if candidate is None or source is None:
            raise StoredPayloadError("日记任务缺少生成结果")
        meta = source.payload.get("WINDOW_META")
        if (
            not isinstance(meta, dict) or meta.get("memory_date") != self.memory_date.isoformat()
            or candidate.memory_date != self.memory_date
            or candidate.source_window_ids != source.source_window_ids
            or not candidate.collect_source_turn_ids() <= source.numbering.covered_turn_ids()
        ):
            raise StoredPayloadError("日记候选与生成时的来源不一致")
        return candidate

    def build_review_input(self) -> DailyReviewInput:
        """为审核和修改构造独立的材料副本。

        Returns:
            校验后的候选、原编号表和可独立使用的对话材料副本。

        Raises:
            StoredPayloadError: 候选缺失或与生成快照不一致。
        """
        candidate = self.get_candidate()
        source = self.review_source
        assert source is not None  # get_candidate 已核对快照存在。
        # 冻结数据类不会冻结嵌套字典，给审核器独立副本以保护下次重试的输入。
        return DailyReviewInput(deepcopy(source.payload), source.numbering, candidate)
