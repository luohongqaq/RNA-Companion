"""编排长期记忆分支的断点恢复、首屏预检索、自主选材与独立异常降级。

由顶层 `RecallService` 并发调用。本服务只关心长期记忆分支自己的执行闭环：
1. 已交卷时直接从 `MemoryBranchProgress` 复用终选结果与编号表；
2. 尚未交卷时读取近期已采用回合历史、执行 `MemoryPreflightService` 首屏预检索并落库；
3. 调用 `MemorySelectionService` 跑完多步选材与强制交卷；
4. 遇到可降级异常时独立落库 `degraded=True`，不阻断其他并发召回分支。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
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
from features.recall.recall_progress_service import RecallProgressService
from .domain.progress import MemoryBranchProgress
from .domain.selection import MemorySelectionOutcome
from .preflight_service import MemoryPreflightService
from .selection_service import MemorySelectionService

ListRecentAdoptedTurnIds = Callable[..., Awaitable[tuple[str, ...]]]
NowSource = Callable[[], datetime]

class MemoryRecallService:
    """负责单回合长期记忆分支完整召回流程的内部业务服务。"""

    def __init__(
        self,
        *,
        progress_service: RecallProgressService,
        preflight_service: MemoryPreflightService,
        selection_service: MemorySelectionService,
        list_recent_adopted_turn_ids: ListRecentAdoptedTurnIds,
        clock: NowSource | None = None,
    ) -> None:
        """注入公共进度服务、首屏预检索服务、选材循环服务与历史回合查询回调。

        Args:
            progress_service: 公共召回进度与步骤持久化服务。
            preflight_service: 长期记忆首轮查询与首屏预检索服务。
            selection_service: 长期记忆多步探索、重放与强制交卷服务。
            list_recent_adopted_turn_ids: 查询最近已正式采用回合标识的回调。
            clock: 可选当前时间提供方，测试可固定时钟。
        """
        self._progress_service = progress_service
        self._preflight_service = preflight_service
        self._selection_service = selection_service
        self._list_recent_adopted_turn_ids = list_recent_adopted_turn_ids
        self._clock = clock or BackendTime.now

    async def recall(
        self,
        context: RecallExecutionContext,
        progress: TurnRecallProgress,
    ) -> MemorySelectionOutcome:
        """执行或恢复长期记忆分支的预检索与自主选材。

        Args:
            context: 整次召回各分支共用的只读执行上下文。
            progress: 当前回合已认领或恢复的主任务进度快照。

        Returns:
            包含终选记录、编号表、游标表与步数的 `MemorySelectionOutcome`。
        """
        # 1. 已交卷的分支直接恢复落库结果，避免重复调模型。
        memory_progress = MemoryBranchProgress.from_branch_progress(
            progress.branch_progress(RecallBranch.MEMORY),
        )
        restored = memory_progress.to_selection_outcome()
        if restored is not None:
            return restored

        try:
            # 2. 读取最近 3 个已采用回合的历史召回轨迹，供首屏预检索参考。
            recent_turn_ids = await self._list_recent_adopted_turn_ids(
                context.conversation_id, before_turn_id=context.turn_id, limit=3,
            )
            recent_histories = (
                await self._progress_service.read_recent_turn_histories(
                    context.conversation_id, recent_turn_ids, branch=RecallBranch.MEMORY,
                )
                if recent_turn_ids
                else ()
            )

            # 3. 执行首屏预检索并保存分支进度，确保中断恢复时直接复用查询词与首屏编号。
            current_time = self._clock()
            selection_input = await self._preflight_service.prepare(
                context=context,
                recent_turn_histories=recent_histories,
                numbering=memory_progress.numbering,
                cursor_table=memory_progress.cursor_table,
                existing_query_record=memory_progress.query_record,
                remaining_search_seconds=context.remaining_search_seconds(now=current_time),
                now=current_time,
            )
            memory_progress = memory_progress.with_preflight(selection_input.preflight)
            await self._progress_service.save_branch_progress(
                context.recall_id,
                execution_epoch=context.execution_epoch,
                branch_progress=memory_progress.to_branch_progress(),
                now=self._clock(),
            )

            # 4. 进入多步选材工具循环与强制交卷。
            return await self._selection_service.select_memories(
                context=context,
                branch_progress=memory_progress,
                selection_input=selection_input,
                clock=self._clock,
            )
        except (asyncio.CancelledError, SnapshotUnavailableError, RecallOwnershipLostError):
            raise
        except Exception as exc:
            logger.warning(
                "recall.memory_branch_degraded error=%s location=%s",
                type(exc).__name__, logger.location(exc),
            )
            degraded_progress = memory_progress.with_degraded(
                unresolved_reason=f"长期记忆分支异常降级：{type(exc).__name__}",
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


__all__ = ["ListRecentAdoptedTurnIds", "MemoryRecallService"]
