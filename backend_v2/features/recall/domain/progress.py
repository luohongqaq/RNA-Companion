"""定义单回合在线召回的主任务进度、统一分支进度信封与历史轨迹模型。

本文件只承载跨分支共用的召回生命周期模型，不依赖任何具体分支的内部领域类型：
- `TurnRecallProgress` 保存整回合召回的主任务状态、快照锚点、搜索截止时间与最终总结；
- `RecallBranchProgress` 保存单条并发选材分支的阶段、序列化内部状态 `progress_payload`、
  已落库步骤 `steps` 与降级状态，具体内容由各分支自有进度模型编解码；
- `RecallTurnHistory` 保存历史已采用回合中指定分支的步骤与终选载荷，供跨回合滑动窗口参考。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from contracts.recall import RecallResult, RecallStatus
from shared.time import BackendTime

from .execution import RecallStep
from .selection import RecallReason


class RecallBranch(StrEnum):
    """在线召回的独立选材分支标识，与 `branches/` 子目录一一对应。"""

    MEMORY = "memory"
    USER_PROFILE = "user_profile"


class RecallRunStatus(StrEnum):
    """召回记录在数据库中的运行生命周期状态。"""

    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class RecallStage(StrEnum):
    """一次在线召回的业务阶段，供崩溃恢复判断下一步起点。"""

    INITIALIZING = "initializing"
    PREFLIGHT = "preflight"
    EXPLORING = "exploring"
    SUMMARIZING = "summarizing"


class RecallOwnershipLostError(Exception):
    """执行代次已过期或记录不再处于运行态，拒绝旧执行者覆写进度。"""

    def __init__(self, message: str, *, recall_id: str | None = None) -> None:
        """记录所有权丢失原因及可选的所属召回标识。

        Args:
            message: 面向日志与排查的错误说明。
            recall_id: 可选的对应召回记录标识，供上层降级返回 `RecallResult` 时保留追踪。
        """
        super().__init__(message)
        self.recall_id = recall_id


@dataclass(frozen=True, kw_only=True)
class RecallBranchProgress:
    """单条选材分支在当前回合的独立进度与降级状态信封。

    不同分支并发写入各自 `(recall_id, branch)` 行，互不覆盖；崩溃恢复时已交卷分支
    直接复用已落库结果，未交卷分支独立续跑，为后续扩展新分支预留统一结构。

    Attributes:
        branch: 所属召回分支标识（如 `memory`、`user_profile`）。
        stage: 分支当前所处阶段。
        progress_payload: 分支内部强类型进度序列化后的字典（对应持久化 `progress_json`）。
        steps: 该分支按 `step_index` 升序排列的已落库步骤元组。
        degraded: 分支是否发生异常或未完成交卷并已独立降级。
        error_type: 降级时的异常或错误类型名；未降级时为 None。
        error_message: 降级时的错误说明；未降级时为 None。
        updated_at: 最近一次落库 UTC 时间。
    """

    branch: RecallBranch
    stage: RecallStage
    progress_payload: dict[str, Any] = field(default_factory=dict)
    steps: tuple[RecallStep, ...] = ()
    degraded: bool = False
    error_type: str | None = None
    error_message: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class TurnRecallProgress:
    """单个对话回合指定输入版本的主任务召回进度快照。

    snapshot_version 为 None 表示尚未固定记忆目录版本；0 表示角色当时无任何正式记忆。
    各选材分支的编号表、短游标、查询词、步骤与终选结果统一保存在 `branch_progresses` 中。

    Attributes:
        recall_id: 本次召回运行的唯一标识。
        character_id: 召回所属角色标识。
        conversation_id: 所属对话标识。
        turn_id: 所属对话回合标识。
        input_version: 对应的回合输入版本号。
        job_id: 驱动本次召回的回复任务标识。
        retry_count: 回复任务的重领次数。
        execution_epoch: 单次执行代次，用于防止旧执行者覆写进度。
        run_status: 召回记录的运行生命周期状态。
        stage: 主任务当前所处的召回业务阶段。
        snapshot_version: 本回合锁定的目录快照版本；未固定时为 None。
        search_deadline_at: 搜索阶段允许运行的 UTC 截止时间。
        branch_progresses: 本回合各并发选材分支的独立进度信封元组。
        result_status: 交付给回复侧的公开结果状态；未完成时为 None。
        reason: 召回结束的业务原因；未结束时为 None。
        summary_text: 汇总后交付给回复模型的记忆正文；未生成时为 None。
        error_type: 失败或降级时的异常类型名；无错误时为 None。
        error_message: 失败或降级时的错误说明；无错误时为 None。
        created_at: 召回记录创建 UTC 时间。
        updated_at: 召回记录最近更新 UTC 时间。
        completed_at: 召回记录完成 UTC 时间；未完成时为 None。
    """

    recall_id: str
    character_id: str
    conversation_id: str
    turn_id: str
    input_version: int
    job_id: str
    retry_count: int
    execution_epoch: int
    run_status: RecallRunStatus
    stage: RecallStage
    snapshot_version: int | None
    search_deadline_at: datetime
    branch_progresses: tuple[RecallBranchProgress, ...] = ()
    result_status: RecallStatus | None = None
    reason: RecallReason | None = None
    summary_text: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None

    @property
    def is_completed(self) -> bool:
        """判断本回合召回是否已彻底完成并产出可复用的最终结果。"""
        return self.run_status is RecallRunStatus.COMPLETED and self.result_status is not None

    def to_result(self) -> RecallResult | None:
        """当本回合召回已完成时，转换为交付给回复侧的公开结果。

        Returns:
            已完成时返回 RecallResult；仍在运行或已取消时返回 None。
        """
        if not self.is_completed or self.result_status is None:
            return None
        return RecallResult(
            recall_id=self.recall_id,
            status=self.result_status,
            summary=self.summary_text or "",
        )

    def remaining_search_seconds(self, now: datetime | None = None) -> float:
        """计算距离搜索截止时间还剩多少秒（已过期时返回 0.0）。

        Args:
            now: 当前时间，省略时取后端当前时间。

        Returns:
            剩余搜索秒数，下限为 0.0。
        """
        current = BackendTime.utc(now or BackendTime.now())
        deadline = BackendTime.utc(self.search_deadline_at)
        return max(0.0, (deadline - current).total_seconds())

    def branch_progress(self, branch: RecallBranch) -> RecallBranchProgress | None:
        """按分支标识查找当前回合已落库的分支进度信封。"""
        for entry in self.branch_progresses:
            if entry.branch is branch:
                return entry
        return None


@dataclass(frozen=True, kw_only=True)
class RecallTurnHistory:
    """单个已采用历史对话回合中指定分支的召回过程摘要，供后续对话回合滑动窗口参考。

    Attributes:
        turn_id: 历史对话回合标识。
        input_version: 该回合被采用时对应的输入版本号。
        branch: 对应的召回分支标识。
        reason: 该回合召回结束的业务原因。
        steps: 该回合对应分支执行过的召回步骤元组。
        selection_payload: 该分支固化的终选 JSON 字典；缺失时为 None。
        completed_at: 该回合召回完成 UTC 时间。
    """

    turn_id: str
    input_version: int
    branch: RecallBranch = RecallBranch.MEMORY
    reason: RecallReason | None
    steps: tuple[RecallStep, ...]
    selection_payload: dict[str, Any] | None = None
    completed_at: datetime | None


__all__ = [
    "RecallBranch",
    "RecallBranchProgress",
    "RecallOwnershipLostError",
    "RecallRunStatus",
    "RecallStage",
    "RecallTurnHistory",
    "TurnRecallProgress",
]
