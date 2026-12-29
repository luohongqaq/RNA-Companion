"""映射在线记忆召回进度主表、分支进度表、步骤表与跨回合工具缓存表的数据库行。

仅在 `features/recall/store/` 内部使用，表结构以 `module_db_schema.py` 为准。
`TurnRecallProgressRow` 对应 `turn_recall_progress`；
`RecallBranchProgressRow` 对应 `recall_branch_progress`；
`RecallStepRow` 对应 `recall_steps`；
`RecallToolCacheRow` 对应 `recall_tool_cache`。
"""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from contracts.recall import RecallStatus
from infrastructure.sqlite.base import Base
from infrastructure.sqlite.types import JSONText, UTCDateTime

from ..branches.memory.domain.search import RecallToolCacheRecord
from ..domain.execution import RecallStep, RecallToolExecution
from ..domain.progress import (
    RecallBranch,
    RecallBranchProgress,
    RecallRunStatus,
    RecallStage,
    TurnRecallProgress,
)
from ..domain.selection import RecallReason


class TurnRecallProgressRow(Base):
    """单个对话回合指定输入版本的召回进度主行。"""

    __tablename__ = "turn_recall_progress"
    __table_args__ = (
        UniqueConstraint(
            "character_id", "conversation_id", "turn_id", "input_version",
            name="ux_turn_recall_progress_input",
        ),
        CheckConstraint("run_status IN ('running', 'completed', 'cancelled')"),
        CheckConstraint("stage IN ('initializing', 'preflight', 'exploring', 'summarizing')"),
        Index("ix_turn_recall_progress_pinned", "character_id", "run_status", "snapshot_version"),
        Index("ix_turn_recall_progress_turn", "conversation_id", "turn_id", "input_version"),
        Index("ix_turn_recall_progress_running_deadline", "run_status", "search_deadline_at"),
    )

    recall_id: Mapped[str] = mapped_column(Text, primary_key=True)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    turn_id: Mapped[str] = mapped_column(Text, nullable=False)
    input_version: Mapped[int] = mapped_column(Integer, nullable=False)
    job_id: Mapped[str] = mapped_column(Text, nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    execution_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    run_status: Mapped[str] = mapped_column(Text, nullable=False)
    stage: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot_version: Mapped[int | None] = mapped_column(Integer)
    search_deadline_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    result_status: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    summary_text: Mapped[str | None] = mapped_column(Text)
    error_type: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    def to_domain(
        self,
        branch_progresses: tuple[RecallBranchProgress, ...] = (),
    ) -> TurnRecallProgress:
        """将数据库主行与已加载的分支进度组装为不可变领域对象。

        Args:
            branch_progresses: 本回合各并发选材分支的独立进度元组（含各自步骤）。

        Returns:
            完整的单回合主任务召回进度领域对象。
        """
        return TurnRecallProgress(
            recall_id=self.recall_id,
            character_id=self.character_id,
            conversation_id=self.conversation_id,
            turn_id=self.turn_id,
            input_version=self.input_version,
            job_id=self.job_id,
            retry_count=self.retry_count,
            execution_epoch=self.execution_epoch,
            run_status=RecallRunStatus(self.run_status),
            stage=RecallStage(self.stage),
            snapshot_version=self.snapshot_version,
            search_deadline_at=self.search_deadline_at,
            branch_progresses=branch_progresses,
            result_status=RecallStatus(self.result_status) if self.result_status else None,
            reason=RecallReason(self.reason) if self.reason else None,
            summary_text=self.summary_text,
            error_type=self.error_type,
            error_message=self.error_message,
            created_at=self.created_at,
            updated_at=self.updated_at,
            completed_at=self.completed_at,
        )


class RecallBranchProgressRow(Base):
    """并发选材分支的独立进度行，按 `(recall_id, branch)` 隔离保存内部进度与降级状态。"""

    __tablename__ = "recall_branch_progress"
    __table_args__ = (
        CheckConstraint(
            "stage IN ('initializing', 'preflight', 'exploring', 'summarizing')",
            name="ck_recall_branch_progress_stage",
        ),
        CheckConstraint("degraded IN (0, 1)", name="ck_recall_branch_progress_degraded"),
    )

    recall_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("turn_recall_progress.recall_id", ondelete="CASCADE"),
        primary_key=True,
    )
    branch: Mapped[str] = mapped_column(Text, primary_key=True)
    stage: Mapped[str] = mapped_column(Text, nullable=False)
    progress_json: Mapped[dict[str, Any]] = mapped_column(JSONText(), nullable=False)
    degraded: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    error_type: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

    def to_domain(self, *, steps: tuple[RecallStep, ...] = ()) -> RecallBranchProgress:
        """将分支进度行与对应步骤还原为不可变领域信封。"""
        return RecallBranchProgress(
            branch=RecallBranch(self.branch),
            stage=RecallStage(self.stage),
            progress_payload=dict(self.progress_json or {}),
            steps=steps,
            degraded=bool(self.degraded),
            error_type=self.error_type,
            error_message=self.error_message,
            updated_at=self.updated_at,
        )


class RecallStepRow(Base):
    """选材或搜索过程中的单一步骤行，保存模型输出与工具调用执行记录。"""

    __tablename__ = "recall_steps"

    recall_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("turn_recall_progress.recall_id", ondelete="CASCADE"),
        primary_key=True,
    )
    branch: Mapped[str] = mapped_column(
        Text,
        primary_key=True,
        server_default=text("'memory'"),
    )
    step_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    assistant_output_json: Mapped[dict[str, Any]] = mapped_column(JSONText(), nullable=False)
    tool_executions_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONText(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

    def to_domain(self) -> RecallStep:
        """将数据库步骤行还原为不可变领域对象。

        Returns:
            包含模型输出与工具调用执行记录的 RecallStep。
        """
        output = self.assistant_output_json or {}
        tool_executions = tuple(
            RecallToolExecution.from_dict(item)
            for item in (self.tool_executions_json or ())
        )
        return RecallStep(
            step_index=self.step_index,
            assistant_text=str(output.get("assistant_text", "")),
            submission_only=output.get("submission_only", False),
            reasoning_content=output.get("reasoning_content"),
            tool_executions=tool_executions,
            created_at=self.created_at,
        )

    def apply_domain(self, step: RecallStep) -> None:
        """用领域步骤对象更新当前 ORM 行的模型输出与工具执行记录。

        Args:
            step: 最新的召回步骤对象。
        """
        self.assistant_output_json = {
            "assistant_text": step.assistant_text,
            "submission_only": step.submission_only,
            "reasoning_content": step.reasoning_content,
        }
        self.tool_executions_json = [
            execution.to_dict() for execution in step.tool_executions
        ]

    @classmethod
    def from_domain(
        cls,
        recall_id: str,
        step: RecallStep,
        now: datetime,
        *,
        branch: RecallBranch = RecallBranch.MEMORY,
    ) -> "RecallStepRow":
        """将领域步骤对象转换为可持久化的数据库行。

        Args:
            recall_id: 所属召回标识。
            step: 待写入的召回步骤。
            now: 落库 UTC 时间。
            branch: 步骤归属的召回分支，默认长期记忆分支。

        Returns:
            尚未加入会话的步骤 ORM 行。
        """
        row = cls(
            recall_id=recall_id,
            branch=branch.value,
            step_index=step.step_index,
            assistant_output_json={},
            tool_executions_json=[],
            created_at=step.created_at or now,
        )
        row.apply_domain(step)
        return row


class RecallToolCacheRow(Base):
    """按固定快照版本跨回合复用的底层工具命中缓存行。"""

    __tablename__ = "recall_tool_cache"
    __table_args__ = (
        Index("ix_recall_tool_cache_version", "character_id", "snapshot_version"),
    )

    character_id: Mapped[str] = mapped_column(Text, primary_key=True)
    snapshot_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    tool_name: Mapped[str] = mapped_column(Text, primary_key=True)
    args_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    args_json: Mapped[dict[str, Any]] = mapped_column(JSONText(), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONText(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

    def to_domain(self) -> RecallToolCacheRecord:
        """将数据库缓存行还原为领域缓存项。

        Returns:
            包含规范化参数与底层业务结果的 RecallToolCacheRecord。
        """
        return RecallToolCacheRecord(
            character_id=self.character_id,
            snapshot_version=self.snapshot_version,
            tool_name=self.tool_name,
            args_hash=self.args_hash,
            arguments=dict(self.args_json or {}),
            payload=dict(self.payload_json or {}),
            created_at=self.created_at,
        )
