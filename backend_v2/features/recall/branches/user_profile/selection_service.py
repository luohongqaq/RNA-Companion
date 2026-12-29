"""编排用户画像在线选材分支的首屏目录、逐步持久化、崩溃重放与强制交卷。

本服务与长期记忆选材分支（`MemorySelectionService`）完全对称：
1. 在固定的 `snapshot_version` 下只读当前有效的用户画像（不含归档与内部原话证据）；
2. 零用户画像时直接短路返回 `EMPTY_STORE`，不调用模型；
3. 首屏目录加载后立即保存分支预检进度；启动循环前重放已落库的 `recall_steps(branch='user_profile')`，
   严格区分 `ERROR`、`OK` 与 `PENDING` 工具调用，确保中途崩溃重启不重复调模型；
4. 每步先落库 `PENDING` 步骤，工具执行完毕后再同事务保存完成态步骤与最新分支进度；
5. 搜索预算或步数耗尽后切入仅暴露 `finish_user_profile_selection` 的强制交卷阶段，
   全程向上传播 `asyncio.CancelledError`。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from shared.errors import TemporaryFailure
from shared.llm import LlmMessage, LlmToolCall
from shared.time import BackendTime

from features.recall.config import RecallConfig
from features.recall.diagnostics import logger
from features.recall.domain.context import RecallExecutionContext
from features.recall.domain.cursor import RecallCursorTable
from features.recall.domain.execution import (
    RecallStep,
    SelectionLoopResult,
    RecallToolExecution,
    ToolExecutionStatus,
)
from features.recall.domain.progress import RecallStage
from features.recall.domain.selection import RecallReason, SelectionStepInput, SelectionStepResponse
from features.recall.recall_progress_service import RecallProgressService
from features.recall.selection.messages import SelectionBudget
from features.recall.writer import RecallWriter
from .domain.numbering import UserProfileNumbering
from .domain.progress import UserProfileBranchProgress
from .domain.selection import UserProfileFinalSelection, UserProfileSelectionOutcome
from .domain.tools import UserProfileRecallTool
from .input_processor import CountByCategory, ListSnapshotUserProfiles, UserProfileInputProcessor
from .tools.definitions import UserProfileToolDefinitions
from .tools.executor import UserProfileToolExecutor

NowSource = Callable[[], datetime]

_ALL_USER_PROFILE_TOOLS = tuple(UserProfileToolDefinitions.build(submission_only=False))
_SUBMISSION_USER_PROFILE_TOOLS = tuple(UserProfileToolDefinitions.build(submission_only=True))
_FINISH_TOOL_NAME = UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION.value
_EXPLORATION_REMINDER = (
    "请不要直接回复正文。如需查看栏目请调用 read_user_profile_category，"
    "已有把握或无需参考用户画像请单独调用 finish_user_profile_selection。"
)
_SUBMISSION_REMINDER = "强制交卷阶段必须且只能单独调用 finish_user_profile_selection。"
_MIXED_BATCH_ERROR = (
    "finish_user_profile_selection 必须单独调用，"
    "不能与 read_user_profile_category 混在同一批请求中。"
)


class UserProfileSelectionService:
    """编排单回合用户画像在线选材的首屏目录、逐步落库、断点重放与强制交卷。"""

    def __init__(
        self,
        *,
        writer: RecallWriter,
        list_user_profiles: ListSnapshotUserProfiles,
        count_by_category: CountByCategory,
        progress_service: RecallProgressService,
        config: RecallConfig | None = None,
    ) -> None:
        """注入选材模型端口、快照用户画像查询回调、公共进度服务与召回配置。"""
        self._writer = writer
        self._progress_service = progress_service
        self._config = config or RecallConfig()
        self._input_processor = UserProfileInputProcessor(list_user_profiles, count_by_category, self._config)
        self._tool_executor = UserProfileToolExecutor(list_user_profiles, self._config)

    async def select_user_profiles(
        self,
        context: RecallExecutionContext,
        branch_progress: UserProfileBranchProgress,
        *,
        recent_hints: Sequence[str] = (),
        clock: NowSource = BackendTime.now,
    ) -> UserProfileSelectionOutcome:
        """执行或恢复一次完整的用户画像在线选材流程。

        Args:
            context: 整次召回各分支共用的只读执行上下文。
            branch_progress: 用户画像分支当前已落库的进度快照。
            recent_hints: 可选的近期用户画像选材跨回合提示。
            clock: 取当前时间的可注入函数，默认 `BackendTime.now`。

        Returns:
            包含终选用户画像记录、独立编号表、短游标表与步数的 `UserProfileSelectionOutcome`。
        """
        cursor_table = RecallCursorTable()

        # 1. 快照版本为 0 时直接判定为空画像库，零模型开销。
        if context.snapshot_version <= 0:
            return UserProfileSelectionOutcome(
                final_selection=UserProfileFinalSelection(reason=RecallReason.EMPTY_STORE),
                numbering=UserProfileNumbering(),
                cursor_table=cursor_table,
                step_count=0,
            )

        # 2. 读取首屏目录：零画像直接短路；否则落库首屏预检进度（恢复时不覆盖已有进度）。
        screen = await self._input_processor.load_initial_screen(
            context.character_id, context.snapshot_version,
        )
        numbering = screen.numbering
        if not screen.items and not screen.categories:
            return UserProfileSelectionOutcome(
                final_selection=UserProfileFinalSelection(reason=RecallReason.EMPTY_STORE),
                numbering=numbering,
                cursor_table=cursor_table,
                step_count=0,
            )

        profile_progress = branch_progress
        if profile_progress.stage is RecallStage.INITIALIZING:
            profile_progress = profile_progress.with_preflight(numbering, cursor_table=cursor_table)
            await self._progress_service.save_branch_progress(
                context.recall_id,
                execution_epoch=context.execution_epoch,
                branch_progress=profile_progress.to_branch_progress(),
                now=clock(),
            )

        messages = self._input_processor.build_initial_messages(
            context=context,
            recent_hints=recent_hints,
            inline_items=screen.items,
            category_overview=screen.categories,
        )

        # 3. 崩溃恢复时按已落库步骤重建多轮消息、编号表与短游标表，并补跑未完成工具。
        replay = await self._replay_saved_steps(
            context=context,
            branch_progress=profile_progress,
            messages=messages,
            numbering=numbering,
            cursor_table=cursor_table,
            clock=clock,
        )
        outcome = replay.progress.to_selection_outcome()

        # 重放时可能已补完交卷工具。只有尚未交卷才继续查阅。
        if outcome is None:
            exploration = await self._run_exploration_loop(
                context=context, replay=replay, messages=messages, clock=clock,
            )
            outcome = exploration.progress.to_selection_outcome()

            # 搜索时间或步数耗尽后只允许交卷，沿用本轮编号表和剩余纠错次数。
            if outcome is None:
                outcome = await self._run_forced_submission(
                    context=context, exploration=exploration, messages=messages, clock=clock,
                )
        return outcome

    async def _replay_saved_steps(
        self,
        *,
        context: RecallExecutionContext,
        branch_progress: UserProfileBranchProgress,
        messages: list[LlmMessage],
        numbering: UserProfileNumbering,
        cursor_table: RecallCursorTable,
        clock: NowSource,
    ) -> SelectionLoopResult[UserProfileBranchProgress]:
        """按已保存的 `recall_steps(branch='user_profile')` 重建消息历史并补跑未完成工具。"""
        profile_progress = branch_progress
        if not profile_progress.steps:
            return SelectionLoopResult(
                progress=replace(profile_progress, numbering=numbering, cursor_table=cursor_table),
                next_step_index=1,
            )

        max_step_index = 0
        for saved_step in profile_progress.steps:
            max_step_index = max(max_step_index, saved_step.step_index)
            tool_calls = tuple(
                LlmToolCall(
                    id=execution.tool_call_id,
                    name=execution.tool_name,
                    arguments=json.dumps(execution.arguments, ensure_ascii=False, separators=(",", ":")),
                )
                for execution in saved_step.tool_executions
            )
            messages.append(LlmMessage(
                role="assistant",
                content=saved_step.assistant_text,
                tool_calls=tool_calls,
                reasoning_content=saved_step.reasoning_content,
            ))
            if not tool_calls:
                messages.append(LlmMessage(
                    role="user",
                    content=_SUBMISSION_REMINDER if saved_step.submission_only else _EXPLORATION_REMINDER,
                ))
                continue

            had_pending = bool(saved_step.pending_tool_executions())
            replayed_executions: list[RecallToolExecution] = []
            replayed_selection: UserProfileFinalSelection | None = None

            if self._is_mixed_submission_batch(tool_calls):
                if had_pending:
                    replayed_executions.extend(
                        self._reject_mixed_batch(tool_calls, messages),
                    )
                else:
                    for execution in saved_step.tool_executions:
                        replayed_executions.append(execution)
                        messages.append(LlmMessage(
                            role="tool",
                            content=json.dumps(
                                self._build_saved_error_payload(execution),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                            tool_call_id=execution.tool_call_id,
                        ))
            else:
                for execution, call in zip(saved_step.tool_executions, tool_calls):
                    if execution.status is ToolExecutionStatus.ERROR:
                        replayed_executions.append(execution)
                        messages.append(LlmMessage(
                            role="tool",
                            content=json.dumps(
                                self._build_saved_error_payload(execution),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                            tool_call_id=call.id,
                        ))
                        continue

                    done_exec, payload, maybe_selection, numbering, cursor_table = (
                        await self._tool_executor.execute_one(
                            character_id=context.character_id,
                            snapshot_version=context.snapshot_version,
                            tool_call_id=call.id,
                            tool_name=call.name,
                            raw_arguments=call.arguments,
                            numbering=numbering,
                            cursor_table=cursor_table,
                        )
                    )
                    replayed_executions.append(done_exec if execution.status is None else execution)
                    messages.append(LlmMessage(
                        role="tool",
                        content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                        tool_call_id=call.id,
                    ))
                    if maybe_selection is not None:
                        replayed_selection = maybe_selection

            if had_pending:
                repaired_step = saved_step.with_executions(tuple(replayed_executions))
                profile_progress = profile_progress.with_step(
                    repaired_step, numbering=numbering, cursor_table=cursor_table,
                )

            # 重放交卷和正常交卷采用同一套规则。已完成的步骤无需再写一遍。
            if replayed_selection is not None:
                profile_progress = replace(profile_progress, numbering=numbering, cursor_table=cursor_table)
                profile_progress = profile_progress.with_submission(replayed_selection)

            if had_pending:
                await self._progress_service.save_selection_step(
                    context, repaired_step, profile_progress.to_branch_progress(), now=clock(),
                )
            elif replayed_selection is not None:
                await self._progress_service.save_branch_progress(
                    context.recall_id, execution_epoch=context.execution_epoch,
                    branch_progress=profile_progress.to_branch_progress(), now=clock(),
                )

            if replayed_selection is not None:
                return SelectionLoopResult(progress=profile_progress, next_step_index=max_step_index + 1)

        # 重放已完成工具也可能重新分配编号，下一步必须沿用重放后的表。
        return SelectionLoopResult(
            progress=replace(profile_progress, numbering=numbering, cursor_table=cursor_table),
            next_step_index=max_step_index + 1,
        )

    async def _run_exploration_loop(
        self,
        *,
        context: RecallExecutionContext,
        replay: SelectionLoopResult[UserProfileBranchProgress],
        messages: list[LlmMessage],
        clock: NowSource,
    ) -> SelectionLoopResult[UserProfileBranchProgress]:
        """在搜索预算与最大步数内逐步落库、执行栏目工具并等待交卷。"""
        profile_progress = replay.progress
        numbering = profile_progress.numbering
        cursor_table = profile_progress.cursor_table
        step_index = replay.next_step_index
        submission_rejections = sum(
            step.counts_as_submission(_FINISH_TOOL_NAME) for step in profile_progress.steps
        )
        already_forced = bool(profile_progress.steps) and profile_progress.steps[-1].submission_only
        if already_forced or submission_rejections > self._config.max_submission_retries:
            return SelectionLoopResult(
                progress=profile_progress, next_step_index=step_index, submission_rejections=submission_rejections,
            )

        while step_index <= self._config.max_selection_steps:
            remaining_seconds = context.remaining_search_seconds(now=clock())
            if remaining_seconds <= 0.0:
                break

            step_messages = self._with_runtime_budget_message(
                messages,
                remaining_seconds=remaining_seconds,
                submission_only=False,
            )
            response = await self._invoke_selection_step(
                step_messages,
                tools=_ALL_USER_PROFILE_TOOLS,
                timeout_seconds=remaining_seconds,
            )
            if response is None:
                break

            # 先落库模型响应（工具状态为 PENDING），确保中途崩溃可断点重放。
            messages.append(response.to_assistant_message())
            # 先保存模型提出的调用。中断后可按本步记录补跑尚未完成的工具。
            step = RecallStep.from_response(step_index, response)
            profile_progress = profile_progress.with_step(
                step, numbering=numbering, cursor_table=cursor_table,
            )
            await self._progress_service.save_selection_step(
                context, step, profile_progress.to_branch_progress(), now=clock(),
            )

            if not response.tool_calls:
                messages.append(LlmMessage("user", _EXPLORATION_REMINDER))
                step_index += 1
                continue

            if self._is_mixed_submission_batch(response.tool_calls):
                rejected_executions = self._reject_mixed_batch(response.tool_calls, messages)
                rejected_step = step.with_executions(rejected_executions)
                profile_progress = profile_progress.with_step(
                    rejected_step, numbering=numbering, cursor_table=cursor_table,
                )
                await self._progress_service.save_selection_step(
                    context, rejected_step, profile_progress.to_branch_progress(), now=clock(),
                )
                step_index += 1
                continue

            tool_results = await self._tool_executor.execute_step_tools(
                context=context,
                tool_calls=response.tool_calls,
                numbering=numbering,
                cursor_table=cursor_table,
                messages=messages,
                clock=clock,
            )
            numbering = tool_results.numbering
            cursor_table = tool_results.cursor_table
            final_selection = tool_results.final_selection
            submission_rejections += tool_results.submission_rejections

            # 仍是同一个选材步骤，沿用原序号补上各项工具的执行结果。
            step = step.with_executions(tool_results.executions)
            profile_progress = profile_progress.with_step(
                step, numbering=numbering, cursor_table=cursor_table,
            )
            if final_selection is not None:
                profile_progress = profile_progress.with_submission(final_selection)
            await self._progress_service.save_selection_step(
                context, step, profile_progress.to_branch_progress(), now=clock(),
            )
            step_index += 1

            if final_selection is not None:
                return SelectionLoopResult(
                    progress=profile_progress, next_step_index=step_index, submission_rejections=submission_rejections,
                )
            if tool_results.cutoff_during_tools:
                break
            if submission_rejections > self._config.max_submission_retries:
                break

        return SelectionLoopResult(
            progress=profile_progress, next_step_index=step_index, submission_rejections=submission_rejections,
        )

    async def _run_forced_submission(
        self,
        *,
        context: RecallExecutionContext,
        exploration: SelectionLoopResult[UserProfileBranchProgress],
        messages: list[LlmMessage],
        clock: NowSource,
    ) -> UserProfileSelectionOutcome:
        """在搜索时间耗尽后仅暴露 `finish_user_profile_selection`，有限次纠错并兜底 `INCOMPLETE`。"""
        profile_progress = exploration.progress
        numbering = profile_progress.numbering
        cursor_table = profile_progress.cursor_table
        step_index = exploration.next_step_index
        remaining_attempts = max(0, 1 + self._config.max_submission_retries - exploration.submission_rejections)
        last_failure = "搜索预算耗尽且未能完成用户画像交卷。"

        for _ in range(remaining_attempts):
            step_messages = self._with_runtime_budget_message(
                messages,
                remaining_seconds=0.0,
                submission_only=True,
            )
            response = await self._invoke_selection_step(
                step_messages,
                tools=_SUBMISSION_USER_PROFILE_TOOLS,
                timeout_seconds=self._config.user_profile_forced_submission_timeout_seconds,
            )
            if response is None:
                last_failure = "强制交卷阶段模型调用超时或发生暂时性故障。"
                break

            messages.append(response.to_assistant_message())
            if len(response.tool_calls) != 1 or response.tool_calls[0].name != _FINISH_TOOL_NAME:
                if response.tool_calls:
                    rejected = self._reject_mixed_batch(
                        response.tool_calls, messages, error_text=_SUBMISSION_REMINDER,
                    )
                else:
                    rejected = ()
                    messages.append(LlmMessage("user", _SUBMISSION_REMINDER))
                rejected_step = RecallStep.from_response(
                    step_index, response, executions=rejected, submission_only=True,
                )
                profile_progress = profile_progress.with_step(
                    rejected_step, numbering=numbering, cursor_table=cursor_table,
                )
                await self._progress_service.save_selection_step(
                    context, rejected_step, profile_progress.to_branch_progress(), now=clock(),
                )
                last_failure = "强制交卷阶段未单独调用 finish_user_profile_selection。"
                step_index += 1
                continue

            call = response.tool_calls[0]
            execution, payload, final_selection, numbering, cursor_table = (
                await self._tool_executor.execute_one(
                    character_id=context.character_id,
                    snapshot_version=context.snapshot_version,
                    tool_call_id=call.id,
                    tool_name=call.name,
                    raw_arguments=call.arguments,
                    numbering=numbering,
                    cursor_table=cursor_table,
                )
            )
            messages.append(LlmMessage(
                role="tool",
                content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                tool_call_id=call.id,
            ))
            forced_step = RecallStep.from_response(
                step_index, response, executions=(execution,), submission_only=True,
            )
            profile_progress = profile_progress.with_step(
                forced_step, numbering=numbering, cursor_table=cursor_table,
            )
            if final_selection is not None:
                profile_progress = profile_progress.with_submission(final_selection)
            await self._progress_service.save_selection_step(
                context, forced_step, profile_progress.to_branch_progress(), now=clock(),
            )
            step_index += 1

            if final_selection is not None:
                return UserProfileSelectionOutcome(
                    final_selection=final_selection,
                    numbering=numbering,
                    cursor_table=cursor_table,
                    step_count=max(0, step_index - 1),
                )
            last_failure = execution.result_brief or "交卷校验未通过"

        fallback = UserProfileFinalSelection(
            reason=RecallReason.INCOMPLETE,
            selected=(),
            unresolved=(last_failure,),
            next_turn_hint=f"上一轮用户画像选材未能完成交卷（{last_failure}）。",
        )
        degraded_progress = profile_progress.with_selection(
            final_selection=fallback,
            numbering=numbering,
            cursor_table=cursor_table,
            degraded=True,
            error_type="UserProfileForcedSubmissionFallback",
            error_message=last_failure,
        )
        await self._progress_service.save_branch_progress(
            context.recall_id,
            execution_epoch=context.execution_epoch,
            branch_progress=degraded_progress.to_branch_progress(),
            now=clock(),
        )
        return UserProfileSelectionOutcome(
            final_selection=fallback,
            numbering=numbering,
            cursor_table=cursor_table,
            step_count=max(0, step_index - 1),
        )

    async def _invoke_selection_step(
        self,
        messages: tuple[LlmMessage, ...],
        *,
        tools: tuple[dict[str, Any], ...],
        timeout_seconds: float,
    ) -> SelectionStepResponse | None:
        """调用选材模型；超时或暂时故障返回 None 以便切入强制交卷，绝不吞掉取消信号。"""
        try:
            return await self._writer.request_selection_step(
                SelectionStepInput(
                    messages=messages,
                    tools=tools,
                    timeout_seconds=timeout_seconds,
                )
            )
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TemporaryFailure) as exc:
            logger.warning(
                "recall.user_profile_selection_step_failed error=%s location=%s",
                type(exc).__name__, logger.location(exc),
            )
            return None

    def _with_runtime_budget_message(
        self,
        messages: list[LlmMessage],
        *,
        remaining_seconds: float,
        submission_only: bool,
    ) -> tuple[LlmMessage, ...]:
        """在当前消息副本末尾附加实时剩余搜索时间与终选上限提示。"""
        return SelectionBudget.append_to(
            messages, remaining_seconds=remaining_seconds, submission_only=submission_only,
            max_items=self._config.user_profile_selection_max_items,
            reminder=(
                "本轮用户画像搜索时间已到，现已进入强制交卷阶段，只能单独调用 finish_user_profile_selection。"
                "请立即用已经看到的用户画像编号提交；若仍有未查阅的重要栏目，请使用 incomplete 说明缺口。"
            ),
        )

    @staticmethod
    def _is_mixed_submission_batch(tool_calls: tuple[LlmToolCall, ...]) -> bool:
        """检查是否把 `finish_user_profile_selection` 与其他工具混批或重复提交。"""
        has_finish = any(call.name == _FINISH_TOOL_NAME for call in tool_calls)
        return has_finish and len(tool_calls) > 1

    @staticmethod
    def _reject_mixed_batch(
        tool_calls: tuple[LlmToolCall, ...],
        messages: list[LlmMessage],
        *,
        error_text: str = _MIXED_BATCH_ERROR,
    ) -> tuple[RecallToolExecution, ...]:
        """为整批混调工具逐条回填明确拒绝信息，并返回 `ERROR` 执行记录。"""
        rejected: list[RecallToolExecution] = []
        for call in tool_calls:
            rejected.append(RecallToolExecution(
                tool_call_id=call.id,
                tool_name=call.name,
                arguments=RecallToolExecution.parse_recorded_arguments(call.arguments),
                status=ToolExecutionStatus.ERROR,
                result_brief=error_text,
            ))
            messages.append(LlmMessage(
                role="tool",
                content=json.dumps({"accepted": False, "errors": [error_text]}, ensure_ascii=False),
                tool_call_id=call.id,
            ))
        return tuple(rejected)

    @staticmethod
    def _build_saved_error_payload(execution: RecallToolExecution) -> dict[str, Any]:
        """按已落库的错误记录构造重放时回填给模型的工具错误载荷。"""
        error_text = execution.result_brief or "该次工具调用在上一次执行中已失败。"
        if execution.tool_name == _FINISH_TOOL_NAME:
            return {"accepted": False, "errors": [error_text]}
        return {"errors": [error_text]}
