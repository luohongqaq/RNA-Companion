"""串联在线记忆召回全链路的顶层编排服务。

由回复任务执行器的 `RECALL` 阶段经容器适配调用。本服务只组织整场召回的公共主干：
1. 领取或恢复 `TurnRecallProgress`（已完成的记录直接幂等返回结果）；
2. 固定本回合唯一 `snapshot_version`（版本号为 0 的空记忆库直接完成为 `EMPTY`）；
3. 通过 `RecallContextInputProcessor` 准备各分支共用的只读 `RecallExecutionContext`；
4. 并发调用 `MemoryRecallService`（长期记忆召回）与 `UserProfileRecallService`（用户画像召回）；
5. 调用 `RecallSummaryService` 合并双路终选材料生成记忆摘要；
6. 在总时限内固化结果并释放快照。外部取消时主动释放，写库超时则由过期回收任务处理。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime

from contracts.conversation import Conversation
from contracts.memory import MemorySnapshotVersion, SnapshotUnavailableError
from contracts.recall import RecallRequest, RecallResult, RecallStatus
from shared.jobs import JOB_RUNNER_STOPPED
from shared.time import BackendTime
from shared.usage import bind_usage_character

from .branches.memory.memory_recall_service import MemoryRecallService
from .branches.user_profile.user_profile_recall_service import UserProfileRecallService
from .diagnostics import logger
from .domain.context import RecallExecutionContext
from .domain.progress import (
    RecallOwnershipLostError,
    TurnRecallProgress,
)
from .domain.selection import RecallReason
from .domain.summary import RecallSelections
from .input_processors import RecallContextInputProcessor
from .recall_progress_service import RecallProgressService
from .recall_summary_service import RecallSummaryService

GetConversation = Callable[[str], Awaitable[Conversation]]
ReadSnapshotVersion = Callable[[str], Awaitable[MemorySnapshotVersion]]
NowSource = Callable[[], datetime]



class RecallService:
    """编排单回合在线记忆召回全流程的公开业务服务。"""

    def __init__(
        self,
        *,
        progress_service: RecallProgressService,
        context_input_processor: RecallContextInputProcessor,
        memory_recall_service: MemoryRecallService,
        summary_service: RecallSummaryService,
        get_conversation: GetConversation,
        read_snapshot_version: ReadSnapshotVersion,
        user_profile_recall_service: UserProfileRecallService | None = None,
        clock: NowSource | None = None,
        total_timeout_seconds: float = 20.0,
    ) -> None:
        """注入公共进度服务、上下文准备器、各召回分支服务与合并总结服务。

        Args:
            progress_service: 单回合召回进度、恢复与快照引用管理服务。
            context_input_processor: 准备各分支共用 `RecallExecutionContext` 的输入处理器。
            memory_recall_service: 长期记忆分支召回服务。
            summary_service: 正式正文装填、自动附带去重日记与独立总结服务。
            get_conversation: 按对话标识查询所属角色的回调。
            read_snapshot_version: 读取角色当前记忆目录快照版本号的回调。
            user_profile_recall_service: 可选的用户画像分支召回服务。
            clock: 可选当前时间提供方，测试可固定时钟。
            total_timeout_seconds: 领取到提交的总时限。
        """
        self._progress_service = progress_service
        self._context_input_processor = context_input_processor
        self._memory_recall_service = memory_recall_service
        self._user_profile_recall_service = user_profile_recall_service
        self._summary_service = summary_service
        self._get_conversation = get_conversation
        self._read_snapshot_version = read_snapshot_version
        self._clock = clock or BackendTime.now
        self._total_timeout_seconds = total_timeout_seconds

    async def recall(self, request: RecallRequest) -> RecallResult | None:
        """执行或恢复指定回合与输入版本的完整在线记忆召回。

        Args:
            request: Conversation 传入的对话、回合、输入版本及任务认领信息。

        Returns:
            最终召回结果。领取或写库也超时时返回 None，回复仍可继续。
        """
        # 重放会调整历史时间，实际等待时长统一用事件循环的单调时钟。
        deadline = asyncio.get_running_loop().time() + self._total_timeout_seconds
        limit = asyncio.timeout_at(deadline)
        try:
            with logger.scope(turn_id=request.turn_id, input_version=request.input_version):
                async with limit:
                    return await self._run_recall(request, deadline)
        except TimeoutError:
            if not limit.expired():
                raise
            logger.warning("recall.deadline_exceeded turn_id=%s limit_s=%s", request.turn_id, self._total_timeout_seconds)
            return None

    async def _run_recall(self, request: RecallRequest, deadline: float) -> RecallResult:
        """领取或恢复进度，在截止前提交，主动取消时释放快照。

        Args:
            request: 当前回复任务的召回输入。
            deadline: 整场召回的单调时钟截止点。

        Returns:
            当前输入版本的召回结果。
        """
        with logger.operation("read_conversation"):
            conversation = await self._get_conversation(request.conversation_id)
        character_id = conversation.character_id

        # 1. 领取新进度或接管恢复已有进度；若本输入版本已跑完则直接幂等返回。
        progress: TurnRecallProgress | None = None
        try:
            with logger.operation("claim_or_resume"):
                progress = await self._progress_service.claim_or_resume_progress(
                    character_id, request, now=self._clock(),
                )
            completed = progress.to_result()
            if completed is not None:
                logger.info(
                    "recall.completed recall_id=%s status=%s reused=True",
                    completed.recall_id,
                    completed.status.value,
                )
                return completed
            # 给提交降级材料预留最多半秒。写库也已超时则由过期回收任务释放快照。
            work_deadline = deadline - min(0.5, self._total_timeout_seconds * 0.1)
            with (
                logger.scope(recall_id=progress.recall_id, epoch=progress.execution_epoch),
                bind_usage_character(character_id),
            ):
                return await self._execute_claimed_recall(progress, work_deadline)
        except asyncio.CancelledError as exc:
            if progress is not None and asyncio.get_running_loop().time() < deadline:
                reason = JOB_RUNNER_STOPPED if exc.args == (JOB_RUNNER_STOPPED,) else "cancelled"
                await asyncio.shield(self._cancel_progress_safely(progress, reason))
            raise
        except RecallOwnershipLostError as exc:
            logger.info(
                "recall.ownership_lost recall_id=%s turn_id=%s reason=%s",
                progress.recall_id if progress is not None else exc.recall_id,
                request.turn_id,
                exc,
            )
            return RecallResult(
                recall_id=progress.recall_id if progress is not None else exc.recall_id,
                status=RecallStatus.INCOMPLETE,
                summary="",
            )

    async def _execute_claimed_recall(self, progress: TurnRecallProgress, work_deadline: float) -> RecallResult:
        """在已持有有效执行代次的前提下串行执行固定快照、双路并发召回与合并总结。"""
        started_at = time.monotonic()
        active_progress = progress

        # 2. 固定本回合唯一的记忆目录快照版本；版本为 0（空记忆库）直接完成。
        snapshot_version = active_progress.snapshot_version
        if snapshot_version is None:
            with logger.operation("pin_snapshot"):
                snapshot_info = await self._read_snapshot_version(active_progress.character_id)
                snapshot_version = snapshot_info.current_version
                await self._progress_service.pin_snapshot_version(
                    active_progress.recall_id,
                    execution_epoch=active_progress.execution_epoch,
                    snapshot_version=snapshot_version,
                    now=self._clock(),
                )
            active_progress = replace(active_progress, snapshot_version=snapshot_version)

        # 版本固定后、提交前可能中断，恢复到空快照时同样直接结束。
        if snapshot_version == 0:
            return await self._complete_recall(
                active_progress, started_at, RecallStatus.EMPTY, RecallReason.EMPTY_STORE,
            )

        logger.info(
            "recall.started recall_id=%s turn_id=%s stage=%s snapshot_version=%s",
            active_progress.recall_id,
            active_progress.turn_id,
            active_progress.stage.value,
            snapshot_version,
        )

        # 3. 准备各分支与总结阶段共用的只读执行上下文。
        with logger.operation("prepare_context"):
            context = await self._context_input_processor.prepare_context(
                active_progress, snapshot_version=snapshot_version,
            )

        # 4. 并发调用长期记忆召回服务与用户画像召回服务，随后合并送入单次独立总结；
        # 若原快照版本已被回收不可读，统一降级为 INCOMPLETE 并释放引用。
        try:
            selections = await self._run_selection_branches(context, active_progress, work_deadline)

            # 5. 总结只能使用剩余时间，已经到期时直接取已交卷分支的判断。
            with logger.scope(branch="summary"):
                summary_outcome = await self._summary_service.summarize(
                    context=context, selections=selections, deadline=work_deadline,
                )
        except SnapshotUnavailableError as exc:
            logger.warning(
                "recall.snapshot_unavailable recall_id=%s snapshot_version=%s location=%s",
                active_progress.recall_id,
                snapshot_version,
                logger.location(exc),
            )
            return await self._complete_recall(
                active_progress, started_at, RecallStatus.INCOMPLETE, RecallReason.INCOMPLETE,
                error_type=type(exc).__name__, error_message=str(exc),
            )

        # 6. 固化最终召回结果并释放快照版本引用，供回复组装阶段读取。
        return await self._complete_recall(
            active_progress, started_at, summary_outcome.status, selections.completion_reason(summary_outcome.status),
            summary_text=summary_outcome.summary, error_message=summary_outcome.error_message,
            error_type=summary_outcome.error_type,
        )

    async def _run_selection_branches(
        self, context: RecallExecutionContext, progress: TurnRecallProgress, deadline: float,
    ) -> RecallSelections:
        """并发选材，截止时保留已经交卷的分支。

        Args:
            context: 固定快照下的共用输入。
            progress: 当前执行代次及两路已保存的进度。
            deadline: 为数据库提交预留时间后的截止点。

        Returns:
            按分支保留已完成的选材结果及是否耗尽预算。
        """
        # create_task 复制创建时的上下文，两路同时调用同一个模型时日志仍能区分。
        with logger.scope(branch="memory"):
            memory_task = asyncio.create_task(self._memory_recall_service.recall(context, progress))
        tasks = [memory_task]
        profile_task = None
        if self._user_profile_recall_service is not None:
            with logger.scope(branch="user_profile"):
                profile_task = asyncio.create_task(self._user_profile_recall_service.recall(context, progress))
            tasks.append(profile_task)

        limit = asyncio.timeout_at(deadline)
        try:
            async with limit:
                await asyncio.gather(*tasks)
        except TimeoutError:
            if not limit.expired():
                raise
            logger.warning(
                "recall.work_timeout stage=selection memory_cancelled=%s user_profile_cancelled=%s",
                memory_task.cancelled(), profile_task.cancelled() if profile_task else None,
            )
        finally:
            # 快照失效或换手时，gather 不会主动取消另一分支。
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return RecallSelections(
            memory=None if memory_task.cancelled() else memory_task.result(),
            user_profile=profile_task.result() if profile_task and not profile_task.cancelled() else None,
            timed_out=limit.expired(),
        )

    async def _complete_recall(
        self, progress: TurnRecallProgress, started_at: float,
        status: RecallStatus, reason: RecallReason, *,
        summary_text: str = "", error_type: str | None = None, error_message: str | None = None,
    ) -> RecallResult:
        """提交当前执行轮次的最终结果，提交成功后记录耗时。

        Args:
            progress: 持有执行轮次及固定快照的召回进度。
            started_at: 开始执行时的单调时钟读数。
            status: 交给回复模块的最终状态。
            reason: 结束选材的原因。
            summary_text: 可交付的总结正文。
            error_type: 快照异常类型。
            error_message: 降级时保留的错误信息。

        Returns:
            已持久化的召回结果。
        """
        with logger.operation("complete_progress"):
            result = await self._progress_service.complete_recall_progress(
                progress.recall_id, execution_epoch=progress.execution_epoch,
                result_status=status, reason=reason, summary_text=summary_text,
                error_type=error_type, error_message=error_message, now=self._clock(),
            )
        logger.info(
            "recall.completed recall_id=%s status=%s reason=%s snapshot_version=%s "
            "persisted=True total_duration_ms=%.0f",
            progress.recall_id, result.status.value, reason.value, progress.snapshot_version,
            (time.monotonic() - started_at) * 1000,
        )
        return result

    async def _cancel_progress_safely(self, progress: TurnRecallProgress, reason: str) -> None:
        """释放快照引用并保留中断原因，只有停机允许下一代任务重新召回。"""
        try:
            await self._progress_service.cancel_recall_progress(
                progress.recall_id,
                execution_epoch=progress.execution_epoch,
                reason=reason,
                now=self._clock(),
            )
        except Exception as exc:
            logger.warning(
                "recall.cancel_progress_failed recall_id=%s error_type=%s location=%s",
                progress.recall_id, type(exc).__name__, logger.location(exc),
            )
