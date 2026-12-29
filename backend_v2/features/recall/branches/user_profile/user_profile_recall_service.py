"""编排用户画像分支的断点恢复、自主选材、进度保存与独立异常降级。

由顶层 `RecallService` 并发调用。本服务只关心用户画像分支自己的执行闭环：
1. 已交卷时直接从 `UserProfileBranchProgress` 复用终选结果与独立编号表；
2. 尚未交卷时调用 `UserProfileSelectionService` 执行目录首屏、逐步落库与多步选材；
3. 若选材提前短路结束（如零画像 `EMPTY_STORE`），补落一次终态分支进度；
4. 遇到可降级异常时独立落库 `degraded=True` 并返回空选，绝不影响长期记忆分支。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime

from contracts.memory import SnapshotUnavailableError
from shared.time import BackendTime

from features.recall.diagnostics import logger
from features.recall.domain.context import RecallExecutionContext
from features.recall.domain.progress import (
    RecallBranch,
    RecallOwnershipLostError,
    TurnRecallProgress,
)
from features.recall.domain.selection import RecallReason
from features.recall.recall_progress_service import RecallProgressService
from .domain.progress import UserProfileBranchProgress
from .domain.selection import UserProfileSelectionOutcome
from .selection_service import UserProfileSelectionService

NowSource = Callable[[], datetime]

class UserProfileRecallService:
    """负责单回合用户画像分支完整召回流程的内部业务服务。"""

    def __init__(
        self,
        *,
        progress_service: RecallProgressService,
        selection_service: UserProfileSelectionService,
        clock: NowSource | None = None,
    ) -> None:
        """注入公共进度服务与用户画像选材服务。

        Args:
            progress_service: 公共召回进度与步骤持久化服务。
            selection_service: 用户画像首屏目录、按栏目查阅、逐步落库与强制交卷服务。
            clock: 可选当前时间提供方，测试可固定时钟。
        """
        self._progress_service = progress_service
        self._selection_service = selection_service
        self._clock = clock or BackendTime.now

    async def recall(
        self,
        context: RecallExecutionContext,
        progress: TurnRecallProgress,
    ) -> UserProfileSelectionOutcome:
        """执行或恢复用户画像分支的自主选材。

        Args:
            context: 整次召回各分支共用的只读执行上下文。
            progress: 当前回合已认领或恢复的主任务进度快照。

        Returns:
            包含终选用户画像记录、独立编号表、游标表与步数的 `UserProfileSelectionOutcome`。
        """
        # 1. 已交卷的画像分支直接复用已落库结果，不重复调用模型。
        profile_progress = UserProfileBranchProgress.from_branch_progress(
            progress.branch_progress(RecallBranch.USER_PROFILE),
        )
        restored = profile_progress.to_selection_outcome()
        if restored is not None:
            return restored

        try:
            # 2. 执行画像目录首屏、步骤重放与多步选材循环（过程步骤由 selection_service 实时落库）。
            outcome = await self._selection_service.select_user_profiles(
                context=context,
                branch_progress=profile_progress,
                clock=self._clock,
            )

            # 3. 仅零画像短路（EMPTY_STORE 且未执行任何步骤）时补保存一次终态，
            # 避免覆盖选材服务内部已落库的连续超时降级状态（degraded=True）。
            if outcome.step_count == 0 and outcome.final_selection.reason is RecallReason.EMPTY_STORE:
                completed_progress = profile_progress.with_selection(
                    final_selection=outcome.final_selection,
                    numbering=outcome.numbering,
                    cursor_table=outcome.cursor_table,
                    degraded=False,
                )
                await self._progress_service.save_branch_progress(
                    context.recall_id,
                    execution_epoch=context.execution_epoch,
                    branch_progress=completed_progress.to_branch_progress(),
                    now=self._clock(),
                )
            return outcome
        except (asyncio.CancelledError, SnapshotUnavailableError, RecallOwnershipLostError):
            raise
        except Exception as exc:
            logger.warning(
                "recall.user_profile_branch_degraded error=%s location=%s",
                type(exc).__name__, logger.location(exc),
            )
            degraded_progress = profile_progress.with_degraded(
                unresolved_reason=f"用户画像分支异常降级：{type(exc).__name__}",
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            await self._progress_service.save_branch_progress(
                context.recall_id,
                execution_epoch=context.execution_epoch,
                branch_progress=degraded_progress.to_branch_progress(),
                now=self._clock(),
            )
            outcome = degraded_progress.to_selection_outcome()
            if outcome is None:
                raise  # 没有可交付的降级结果时保留原始异常。
            return outcome


__all__ = ["UserProfileRecallService"]
