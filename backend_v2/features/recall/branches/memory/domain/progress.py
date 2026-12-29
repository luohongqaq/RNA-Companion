"""定义长期记忆选材分支的强类型进度模型与状态转移方法。

由长期记忆分支服务、首屏预检索服务、选材循环服务与进度持久化适配层共用，
负责在内存强类型状态与公共 `RecallBranchProgress` 持久化信封之间无损转换。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Self

from features.recall.domain.cursor import RecallCursorTable
from features.recall.domain.execution import RecallStep, RecallToolExecution
from features.recall.domain.progress import RecallBranch, RecallBranchProgress, RecallStage
from features.recall.domain.selection import RecallReason

from .numbering import MemoryNumbering
from .preparation import MemoryPreflightOutcome, RecallQueryRecord
from .selection import MemoryFinalSelection, MemorySelectionOutcome


@dataclass(frozen=True, kw_only=True)
class MemoryBranchProgress:
    """长期记忆选材分支在当前回合的强类型进度快照。

    Attributes:
        stage: 本分支当前所处阶段（`initializing` / `preflight` / `exploring` / `summarizing`）。
        query_record: 首轮预检索查询词记录；尚未完成首屏预检索时为 None。
        numbering: 本分支已分配的临时正整数编号表。
        cursor_table: 本分支已签发的短游标表。
        steps: 本分支按 `step_index` 升序排列的已落库步骤元组。
        final_selection: 本分支提交或降级兜底后的最终选材记录；尚未交卷时为 None。
        degraded: 本分支是否发生异常或超时未交卷而独立降级。
        error_type: 降级时的异常或错误类型名；未降级时为 None。
        error_message: 降级时的错误说明；未降级时为 None。
        updated_at: 最近一次落库 UTC 时间；尚未落库时为 None。
    """

    stage: RecallStage = RecallStage.INITIALIZING
    query_record: RecallQueryRecord | None = None
    numbering: MemoryNumbering = field(default_factory=MemoryNumbering)
    cursor_table: RecallCursorTable = field(default_factory=RecallCursorTable)
    steps: tuple[RecallStep, ...] = ()
    final_selection: MemoryFinalSelection | None = None
    degraded: bool = False
    error_type: str | None = None
    error_message: str | None = None
    updated_at: datetime | None = None

    @property
    def is_selected(self) -> bool:
        """判断本分支是否已完成选材交卷（含正常空选与异常降级）。"""
        return self.final_selection is not None

    def pending_tool_executions(self) -> tuple[RecallToolExecution, ...]:
        """返回最后一步中尚未落库执行结果的待执行工具调用。"""
        if not self.steps:
            return ()
        return self.steps[-1].pending_tool_executions()

    def with_preflight(self, preflight: MemoryPreflightOutcome) -> Self:
        """记录首屏预检索产出的查询词、编号表与短游标表，推进阶段到 `PREFLIGHT`。"""
        return replace(
            self,
            stage=RecallStage.PREFLIGHT,
            query_record=preflight.query_record,
            numbering=preflight.numbering,
            cursor_table=preflight.cursor_table,
        )

    def with_step(
        self,
        step: RecallStep,
        *,
        numbering: MemoryNumbering | None = None,
        cursor_table: RecallCursorTable | None = None,
    ) -> Self:
        """追加或替换同序号步骤，并可选更新编号表与短游标表。"""
        updated_steps = [existing for existing in self.steps if existing.step_index != step.step_index]
        updated_steps.append(step)
        updated_steps.sort(key=lambda item: item.step_index)
        return replace(
            self,
            stage=RecallStage.EXPLORING,
            steps=tuple(updated_steps),
            numbering=numbering if numbering is not None else self.numbering,
            cursor_table=cursor_table if cursor_table is not None else self.cursor_table,
        )

    def with_selection(
        self,
        *,
        final_selection: MemoryFinalSelection,
        numbering: MemoryNumbering | None = None,
        cursor_table: RecallCursorTable | None = None,
        degraded: bool = False,
        error_type: str | None = None,
        error_message: str | None = None,
    ) -> Self:
        """固化最终选材结果，推进阶段到 `SUMMARIZING`。"""
        return replace(
            self,
            stage=RecallStage.SUMMARIZING,
            numbering=numbering if numbering is not None else self.numbering,
            cursor_table=cursor_table if cursor_table is not None else self.cursor_table,
            final_selection=final_selection,
            degraded=degraded,
            error_type=error_type,
            error_message=error_message,
        )

    def with_degraded(
        self,
        *,
        error_type: str,
        error_message: str,
        unresolved_reason: str | None = None,
    ) -> Self:
        """以独立降级状态结束本分支，标记 `degraded=True` 并保留已有编号与游标表。"""
        unresolved = (unresolved_reason or error_message,)
        return self.with_selection(
            final_selection=MemoryFinalSelection(
                reason=RecallReason.INCOMPLETE,
                selected=(),
                unresolved=unresolved,
            ),
            degraded=True,
            error_type=error_type,
            error_message=error_message,
        )

    def to_selection_outcome(self) -> MemorySelectionOutcome | None:
        """若本分支已交卷，还原为交付总结阶段的 `MemorySelectionOutcome`。"""
        if self.final_selection is None:
            return None
        return MemorySelectionOutcome(
            final_selection=self.final_selection,
            numbering=self.numbering,
            cursor_table=self.cursor_table,
            step_count=len(self.steps),
        )

    def to_progress_payload(self) -> dict[str, Any]:
        """将分支内部状态序列化为可存入 `recall_branch_progress.progress_json` 的字典。"""
        return {
            "query_record": self.query_record.to_dict() if self.query_record is not None else None,
            "numbering": self.numbering.to_list(),
            "cursor_table": self.cursor_table.to_list(),
            "final_selection": (
                self.final_selection.to_dict() if self.final_selection is not None else None
            ),
        }

    def to_branch_progress(self, *, updated_at: datetime | None = None) -> RecallBranchProgress:
        """打包为公共 `RecallBranchProgress` 信封，供统一仓储落库。"""
        return RecallBranchProgress(
            branch=RecallBranch.MEMORY,
            stage=self.stage,
            progress_payload=self.to_progress_payload(),
            steps=self.steps,
            degraded=self.degraded,
            error_type=self.error_type,
            error_message=self.error_message,
            updated_at=updated_at or self.updated_at,
        )

    @classmethod
    def from_branch_progress(cls, branch_progress: RecallBranchProgress | None) -> MemoryBranchProgress:
        """从公共 `RecallBranchProgress` 信封还原长期记忆分支的强类型进度。

        Args:
            branch_progress: 数据库读取出的分支进度信封；尚未落库时为 None。

        Returns:
            对应的 `MemoryBranchProgress`；信封为 None 时返回初始空进度。

        Raises:
            ValueError: 传入的信封不属于 `RecallBranch.MEMORY`。
        """
        if branch_progress is None:
            return cls()
        if branch_progress.branch is not RecallBranch.MEMORY:
            raise ValueError(
                f"期望长期记忆分支进度，但收到分支: {branch_progress.branch.value}",
            )
        payload = branch_progress.progress_payload or {}
        raw_query = payload.get("query_record")
        raw_selection = payload.get("final_selection")
        return cls(
            stage=branch_progress.stage,
            query_record=RecallQueryRecord.from_dict(raw_query) if raw_query else None,
            numbering=MemoryNumbering.from_list(payload.get("numbering") or ()),
            cursor_table=RecallCursorTable.from_list(payload.get("cursor_table") or ()),
            steps=branch_progress.steps,
            final_selection=(
                MemoryFinalSelection.from_dict(raw_selection) if raw_selection else None
            ),
            degraded=branch_progress.degraded,
            error_type=branch_progress.error_type,
            error_message=branch_progress.error_message,
            updated_at=branch_progress.updated_at,
        )


__all__ = ["MemoryBranchProgress"]
