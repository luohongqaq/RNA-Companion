"""映射压缩任务与摘要快照的数据库行。

事务脚本用这些行记录冻结点、领取代次和生成结果。
行对象只在持久化实现内使用，表结构升级由 script 下的迁移脚本负责。
"""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from infrastructure.sqlite.base import Base
from infrastructure.sqlite.types import JSONText, UTCDateTime
from shared.ids import IdGenerator

from shared.jobs import Phase


class CompactionJobRow(Base):
    """给一个窗口产出一份交接摘要的后台任务。

    冻结点一旦写下就不再变：水位越过 80% 时冻结前 N−4 轮，之后聊的内容
    由交接事务当作尾部带走，不会再进这份摘要。
    """

    __tablename__ = "context_jobs"
    __table_args__ = (
        UniqueConstraint("window_id", "frozen_through_turn_seq"),
        CheckConstraint("state IN ('ready', 'running', 'done', 'failed', 'obsolete', 'cancelled')"),
        # 同一个窗口最多一个没跑完的摘要任务。
        Index(
            "ux_context_jobs_live", "window_id", unique=True,
            sqlite_where=text("state IN ('ready', 'running')"),
        ),
        Index("ix_context_jobs_ready", "state", "available_at", "created_at"),
    )

    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    window_id: Mapped[str] = mapped_column(ForeignKey("windows.window_id"), nullable=False)
    frozen_through_turn_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failure_json: Mapped[dict[str, Any] | None] = mapped_column(JSONText())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    seal_request_id: Mapped[str | None] = mapped_column(Text)

    @classmethod
    def schedule(cls, window_id: str, through_turn_seq: int, now: datetime) -> "CompactionJobRow":
        """排一条待领取的摘要任务。

        Args:
            window_id: 所属窗口。
            through_turn_seq: 冻结点，第 1 到这一轮进摘要。
            now: 登记时间。

        Returns:
            尚未落库的任务行。
        """
        return cls(
            job_id=IdGenerator.new("job"),
            window_id=window_id,
            frozen_through_turn_seq=through_turn_seq,
            state=Phase.READY,
            available_at=now,
            retry_count=0,
            created_at=now,
            updated_at=now,
        )

    def is_running_attempt(self, retry_count: int) -> bool:
        """判断已读取的任务仍在运行且由指定代次领取。

        Args:
            retry_count: 领取时的代次。

        Returns:
            是否仍由这次执行负责。
        """
        return self.state == Phase.RUNNING and self.retry_count == retry_count


class ContextSnapshotRow(Base):
    """一份生成好、等着被交接采用的摘要。"""

    __tablename__ = "context_snapshots"
    __table_args__ = (UniqueConstraint("window_id", "through_turn_seq"),)

    snapshot_id: Mapped[str] = mapped_column(Text, primary_key=True)
    window_id: Mapped[str] = mapped_column(ForeignKey("windows.window_id"), nullable=False)
    job_id: Mapped[str] = mapped_column(ForeignKey("context_jobs.job_id"), nullable=False)
    summary_text: Mapped[str] = mapped_column(Text, nullable=False)
    from_turn_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    through_turn_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    adopted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 下一份摘要从结构化内容里读取约定和来源引用。
    summary_json: Mapped[dict[str, Any] | None] = mapped_column(JSONText())

    @classmethod
    def record(
        cls,
        window_id: str,
        job_id: str,
        summary_text: str,
        summary_json: dict[str, Any],
        from_turn_seq: int,
        through_turn_seq: int,
        content_hash: str,
        now: datetime,
    ) -> "ContextSnapshotRow":
        """记下一份摘要。

        Args:
            window_id: 所属窗口。
            job_id: 产出它的任务。
            summary_text: 渲染后的摘要文本。
            summary_json: 结构化摘要，供下一份摘要继承。
            from_turn_seq: 覆盖范围的起点，总是 1。
            through_turn_seq: 覆盖范围的终点。
            content_hash: 摘要文本的哈希。
            now: 生成时间。

        Returns:
            尚未落库的快照行。
        """
        return cls(
            snapshot_id=IdGenerator.new("snapshot"),
            window_id=window_id,
            job_id=job_id,
            summary_text=summary_text,
            summary_json=summary_json,
            from_turn_seq=from_turn_seq,
            through_turn_seq=through_turn_seq,
            content_hash=content_hash,
            state="ready",
            created_at=now,
        )
