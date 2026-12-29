"""编排在线记忆召回的多步探索循环、搜索钟截断与强制交卷。

本服务在 `MemoryPreflightService` 准备好的首屏输入之上，组织简洁清晰的主流程：
1. 用 `SelectionMessageBuilder` 初始化消息并用 `SelectionHistoryReplayer` 重放崩溃断点；
2. 在剩余搜索时间与步数上限内循环：调模型 → 落库步骤 → 逐项执行工具 → 交卷通过即返回；
3. 搜索时间或步数耗尽时切入强制交卷（仅暴露 `finish_selection`，带 60 秒安全超时与 1 次纠错）；
4. 全程不吞掉 `asyncio.CancelledError`，确保用户追加消息或租约丢失时立即退出。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from datetime import datetime
from functools import partial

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
    StepToolResult,
    RecallToolExecution,
    ToolExecutionStatus,
)
from features.recall.domain.selection import SelectionStepInput
from features.recall.recall_progress_service import RecallProgressService
from features.recall.selection.tool_runner import run_selection_tool
from features.recall.writer import RecallWriter
from .domain.execution import MemoryToolContext
from .domain.numbering import MemoryNumbering
from .domain.preparation import MemorySelectionInput
from .domain.progress import MemoryBranchProgress
from .domain.selection import MemoryFinalSelection, MemorySelectionOutcome
from .domain.tools import MemoryRecallTool
from .selection import SelectionHistoryReplayer, SelectionMessageBuilder
from .tools.definitions import MemoryToolDefinitions
from .tools.executor import MemoryToolExecutor

_ALL_TOOLS = tuple(MemoryToolDefinitions.build(submission_only=False))
_SUBMISSION_TOOLS = tuple(MemoryToolDefinitions.build(submission_only=True))


class MemorySelectionService:
    """编排单回合在线记忆选材的探索循环、强制交卷与断点恢复。"""

    def __init__(
        self,
        *,
        writer: RecallWriter,
        tool_executor: MemoryToolExecutor,
        progress_service: RecallProgressService,
        config: RecallConfig | None = None,
    ) -> None:
        """注入选材模型、工具执行器、进度服务与配置。"""
        self._writer = writer
        self._tool_executor = tool_executor
        self._progress_service = progress_service
        self._config = config or RecallConfig()
        self._messages = SelectionMessageBuilder(self._config)
        self._replayer = SelectionHistoryReplayer(
            tool_executor=tool_executor,
            progress_service=progress_service,
        )

    async def select_memories(
        self,
        context: RecallExecutionContext,
        branch_progress: MemoryBranchProgress,
        selection_input: MemorySelectionInput,
        *,
        clock: Callable[[], datetime] = BackendTime.now,
    ) -> MemorySelectionOutcome:
        """运行选材循环直至交卷通过或超时降级，返回供总结阶段使用的选材结果。

        Args:
            context: 整次召回各分支共用的只读执行上下文。
            branch_progress: 长期记忆分支当前已落库的进度快照。
            selection_input: 预检索阶段产出的系统提示词、初始载荷及首屏编号/游标表。
            clock: 可选当前时间回调，测试可注入可控时钟。

        Returns:
            包含最终选材记录、最新编号表、最新短游标表和执行步数的 `MemorySelectionOutcome`。
        """
        started_at = time.monotonic()
        numbering = selection_input.preflight.numbering
        cursor_table = selection_input.preflight.cursor_table

        # 1. 构造初始对话消息（system + initial user 载荷）。
        messages = self._messages.build_initial_messages(selection_input)

        # 2. 崩溃恢复时按已落库步骤重建对话历史，严格区分 ERROR/OK/FALLBACK/PENDING。
        replay = await self._replayer.replay(
            context=context,
            branch_progress=branch_progress,
            messages=messages,
            numbering=numbering,
            cursor_table=cursor_table,
            clock=clock,
        )
        outcome = replay.progress.to_selection_outcome()
        replayed = outcome is not None
        forced = False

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
                forced = True

        logger.info(
            "recall.selection_done recall_id=%s reason=%s steps=%s selected_count=%s "
            "forced=%s replayed=%s duration_ms=%.0f",
            context.recall_id, outcome.final_selection.reason.value, outcome.step_count,
            len(outcome.final_selection.selected), forced, replayed,
            (time.monotonic() - started_at) * 1000,
        )
        return outcome

    async def _run_exploration_loop(
        self,
        *,
        context: RecallExecutionContext,
        replay: SelectionLoopResult[MemoryBranchProgress],
        messages: list[LlmMessage],
        clock: Callable[[], datetime],
    ) -> SelectionLoopResult[MemoryBranchProgress]:
        """在搜索钟与最大步数内执行多步探索循环：请求模型 → 落库 → 执行工具 → 判断交卷。"""
        memory_progress = replay.progress
        numbering = memory_progress.numbering
        cursor_table = memory_progress.cursor_table
        step_index = replay.next_step_index
        # 成功的交卷已在重放时返回。走到这里的交卷都没有通过，包括重放时才完成校验的步骤。
        submission_rejections = sum(step.counts_as_submission() for step in memory_progress.steps)
        already_forced = bool(memory_progress.steps) and memory_progress.steps[-1].submission_only
        if already_forced or submission_rejections > self._config.max_submission_retries:
            return SelectionLoopResult(
                progress=memory_progress, next_step_index=step_index, submission_rejections=submission_rejections,
            )

        while step_index <= self._config.max_selection_steps:
            step_started_at = time.monotonic()
            remaining_seconds = context.remaining_search_seconds(now=clock())
            if remaining_seconds <= 0.0:
                break

            # 1. 请求模型决定下一步工具调用；超时或暂时故障立即跳出探索、进入强制交卷。
            request_messages = self._messages.with_runtime_budget_message(
                messages, remaining_seconds=remaining_seconds, submission_only=False,
            )
            try:
                response = await self._writer.request_selection_step(SelectionStepInput(
                    messages=request_messages,
                    tools=_ALL_TOOLS,
                    timeout_seconds=remaining_seconds,
                ))
            except asyncio.CancelledError:
                raise
            except (TimeoutError, TemporaryFailure) as exc:
                logger.info("recall.exploration_cutoff recall_id=%s reason=%s", context.recall_id, type(exc).__name__)
                break

            # 2. 先落库模型响应（工具状态为 PENDING），确保中途崩溃可断点重放。
            messages.append(response.to_assistant_message())
            # 先保存模型提出的调用。中断后可按本步记录补跑尚未完成的工具。
            step = RecallStep.from_response(step_index, response)
            memory_progress = memory_progress.with_step(
                step, numbering=numbering, cursor_table=cursor_table,
            )
            await self._progress_service.save_selection_step(
                context, step, memory_progress.to_branch_progress(), now=clock(),
            )

            # 3. 拦截空工具回复与混批交卷，引导模型按工具协议修正。
            if not response.tool_calls:
                messages.append(LlmMessage(
                    role="user",
                    content=self._messages.EXPLORATION_REMINDER,
                ))
                step_index += 1
                continue

            has_finish = any(call.name == MemoryRecallTool.FINISH_SELECTION.value for call in response.tool_calls)
            if has_finish and len(response.tool_calls) > 1:
                rejected_executions = self._messages.reject_mixed_batch(response.tool_calls, messages)
                rejected_step = step.with_executions(rejected_executions)
                memory_progress = memory_progress.with_step(
                    rejected_step, numbering=numbering, cursor_table=cursor_table,
                )
                await self._progress_service.save_selection_step(
                    context, rejected_step, memory_progress.to_branch_progress(), now=clock(),
                )
                step_index += 1
                continue

            # 4. 逐项执行工具并回填结果；期间若搜索钟耗尽则截断剩余查阅项。
            tool_results = await self._execute_step_tools(
                context=context,
                tool_calls=response.tool_calls,
                messages=messages,
                numbering=numbering,
                cursor_table=cursor_table,
                clock=clock,
            )
            numbering = tool_results.numbering
            cursor_table = tool_results.cursor_table
            final_selection = tool_results.final_selection
            submission_rejections += tool_results.submission_rejections

            # 5. 短事务落库本步工具执行结果、编号表与短游标表。
            # 仍是同一个选材步骤，沿用原序号补上各项工具的执行结果。
            step = step.with_executions(tool_results.executions)
            memory_progress = memory_progress.with_step(
                step, numbering=numbering, cursor_table=cursor_table,
            )
            if final_selection is not None:
                memory_progress = memory_progress.with_selection(
                    final_selection=final_selection,
                    numbering=numbering,
                    cursor_table=cursor_table,
                )
            await self._progress_service.save_selection_step(
                context, step, memory_progress.to_branch_progress(), now=clock(),
            )
            tool_names = ",".join(execution.tool_name for execution in tool_results.executions) or "none"
            logger.info(
                "recall.step_done recall_id=%s step=%s tools=%s persisted=True duration_ms=%.0f",
                context.recall_id,
                step_index,
                tool_names,
                (time.monotonic() - step_started_at) * 1000,
            )
            step_index += 1

            if final_selection is not None:
                return SelectionLoopResult(
                    progress=memory_progress, next_step_index=step_index, submission_rejections=submission_rejections,
                )

            if tool_results.cutoff_during_tools:
                break

            if submission_rejections > self._config.max_submission_retries:
                fallback = self._messages.build_incomplete_fallback("交卷多次校验失败，已降级结束选材。")
                degraded_branch = memory_progress.with_selection(
                    final_selection=fallback,
                    numbering=numbering,
                    cursor_table=cursor_table,
                    degraded=True,
                    error_type="SubmissionValidationExhausted",
                    error_message="交卷多次校验失败，已降级结束选材。",
                )
                await self._progress_service.save_branch_progress(
                    context.recall_id,
                    execution_epoch=context.execution_epoch,
                    branch_progress=degraded_branch.to_branch_progress(),
                    now=clock(),
                )
                return SelectionLoopResult(
                    progress=degraded_branch, next_step_index=step_index, submission_rejections=submission_rejections,
                )

        return SelectionLoopResult(
            progress=memory_progress, next_step_index=step_index, submission_rejections=submission_rejections,
        )

    async def _execute_step_tools(
        self,
        *,
        context: RecallExecutionContext,
        tool_calls: tuple[LlmToolCall, ...],
        messages: list[LlmMessage],
        numbering: MemoryNumbering,
        cursor_table: RecallCursorTable,
        clock: Callable[[], datetime],
    ) -> StepToolResult[MemoryNumbering, MemoryFinalSelection]:
        """按本次响应中的顺序执行工具，后一个调用沿用前一个调用更新的编号和游标。

        Args:
            context: 当前召回的快照与检索期限。
            tool_calls: 同一次模型响应提出的全部调用。
            messages: 选材对话历史，就地追加每次调用的工具消息。
            numbering: 本步开始时已展示的材料编号表。
            cursor_table: 本步开始时已签发的翻页游标。
            clock: 判断是否还有查阅时间的时钟。

        Returns:
            每个调用的执行记录、更新后的编号和游标，以及交卷和超时情况。
        """
        completed_executions: list[RecallToolExecution] = []
        final_selection: MemoryFinalSelection | None = None
        cutoff_during_tools = False
        step_rejections = 0

        for call_index, call in enumerate(tool_calls):
            is_finish_call = call.name == MemoryRecallTool.FINISH_SELECTION.value
            # 搜索中途也可能耗尽预算。交卷只校验已有编号，搜索截止后仍允许提交。
            remaining = None if is_finish_call else context.remaining_search_seconds(now=clock())
            tool_context = MemoryToolContext(
                character_id=context.character_id,
                snapshot_version=context.snapshot_version,
                numbering=numbering,
                cursor_table=cursor_table,
                user_appellation=context.user_appellation,
            )
            execute = partial(
                self._tool_executor.execute, tool_context, tool_call_id=call.id,
                tool_name=call.name, raw_arguments=call.arguments,
            )
            outcome = await run_selection_tool(execute, tool_name=call.name, remaining_seconds=remaining)
            if outcome is None:
                cutoff_during_tools = True
                for skipped_call in tool_calls[call_index:]:
                    cutoff_msg = "搜索时间已耗尽，本次查询已截断，请立即调用 finish_selection 提交已有材料。"
                    completed_executions.append(RecallToolExecution(
                        tool_call_id=skipped_call.id,
                        tool_name=skipped_call.name,
                        arguments=RecallToolExecution.parse_recorded_arguments(skipped_call.arguments),
                        status=ToolExecutionStatus.ERROR,
                        result_brief=cutoff_msg,
                    ))
                    messages.append(LlmMessage(
                        role="tool",
                        content=json.dumps({"errors": [cutoff_msg]}, ensure_ascii=False),
                        tool_call_id=skipped_call.id,
                    ))
                break

            numbering = outcome.item_numbering
            cursor_table = outcome.cursor_table
            completed_executions.append(outcome.tool_execution)
            messages.append(LlmMessage(
                role="tool",
                content=json.dumps(outcome.to_model_payload(), ensure_ascii=False, separators=(",", ":")),
                tool_call_id=call.id,
            ))
            if is_finish_call:
                if outcome.final_selection is not None:
                    final_selection = outcome.final_selection
                else:
                    step_rejections += 1

        return StepToolResult(
            executions=tuple(completed_executions),
            numbering=numbering,
            cursor_table=cursor_table,
            final_selection=final_selection,
            cutoff_during_tools=cutoff_during_tools,
            submission_rejections=step_rejections,
        )

    async def _run_forced_submission(
        self,
        *,
        context: RecallExecutionContext,
        exploration: SelectionLoopResult[MemoryBranchProgress],
        messages: list[LlmMessage],
        clock: Callable[[], datetime],
    ) -> MemorySelectionOutcome:
        """强制交卷阶段：仅暴露 `finish_selection`，带安全超时上限，校验失败最多重试 1 次。"""
        memory_progress = exploration.progress
        numbering = memory_progress.numbering
        cursor_table = memory_progress.cursor_table
        step_index = exploration.next_step_index
        remaining_attempts = max(0, 1 + self._config.max_submission_retries - exploration.submission_rejections)
        last_error = "搜索时间耗尽且强制交卷未能通过校验。"

        for _ in range(remaining_attempts):
            request_messages = self._messages.with_runtime_budget_message(
                messages, remaining_seconds=0.0, submission_only=True,
            )
            try:
                response = await self._writer.request_selection_step(SelectionStepInput(
                    messages=request_messages,
                    tools=_SUBMISSION_TOOLS,
                    timeout_seconds=self._config.forced_submission_timeout_seconds,
                ))
            except asyncio.CancelledError:
                raise
            except (TimeoutError, TemporaryFailure) as exc:
                last_error = f"强制交卷模型调用失败（{type(exc).__name__}）"
                logger.warning("recall.forced_submission_failed recall_id=%s reason=%s", context.recall_id, last_error)
                break

            messages.append(response.to_assistant_message())

            if (
                len(response.tool_calls) != 1
                or response.tool_calls[0].name != MemoryRecallTool.FINISH_SELECTION.value
            ):
                last_error = self._messages.SUBMISSION_REMINDER
                if response.tool_calls:
                    rejected = self._messages.reject_mixed_batch(response.tool_calls, messages)
                else:
                    rejected = ()
                    messages.append(LlmMessage(role="user", content=last_error))
                rejected_step = RecallStep.from_response(
                    step_index, response, executions=rejected, submission_only=True,
                )
                memory_progress = memory_progress.with_step(
                    rejected_step, numbering=numbering, cursor_table=cursor_table,
                )
                await self._progress_service.save_selection_step(
                    context, rejected_step, memory_progress.to_branch_progress(), now=clock(),
                )
                step_index += 1
                continue

            finish_call = response.tool_calls[0]
            tool_context = MemoryToolContext(
                character_id=context.character_id,
                snapshot_version=context.snapshot_version,
                numbering=numbering,
                cursor_table=cursor_table,
                user_appellation=context.user_appellation,
            )
            outcome = await self._tool_executor.execute(
                tool_context,
                tool_call_id=finish_call.id,
                tool_name=finish_call.name,
                raw_arguments=finish_call.arguments,
            )
            messages.append(LlmMessage(
                role="tool",
                content=json.dumps(outcome.to_model_payload(), ensure_ascii=False, separators=(",", ":")),
                tool_call_id=finish_call.id,
            ))
            forced_step = RecallStep.from_response(
                step_index, response, executions=(outcome.tool_execution,), submission_only=True,
            )
            memory_progress = memory_progress.with_step(
                forced_step, numbering=numbering, cursor_table=cursor_table,
            )
            if outcome.final_selection is not None:
                memory_progress = memory_progress.with_selection(
                    final_selection=outcome.final_selection,
                    numbering=numbering,
                    cursor_table=cursor_table,
                )
            await self._progress_service.save_selection_step(
                context, forced_step, memory_progress.to_branch_progress(), now=clock(),
            )
            logger.info(
                "recall.step_done recall_id=%s step=%s tools=%s forced=True persisted=True",
                context.recall_id,
                step_index,
                outcome.tool_execution.tool_name,
            )
            step_index += 1

            if outcome.final_selection is not None:
                return MemorySelectionOutcome(
                    final_selection=outcome.final_selection, numbering=numbering,
                    cursor_table=cursor_table, step_count=step_index - 1,
                )

            if outcome.receipt and outcome.receipt.errors:
                last_error = "；".join(outcome.receipt.errors)

        fallback = self._messages.build_incomplete_fallback(last_error)
        degraded_branch = memory_progress.with_selection(
            final_selection=fallback,
            numbering=numbering,
            cursor_table=cursor_table,
            degraded=True,
            error_type="ForcedSubmissionFallback",
            error_message=last_error,
        )
        await self._progress_service.save_branch_progress(
            context.recall_id,
            execution_epoch=context.execution_epoch,
            branch_progress=degraded_branch.to_branch_progress(),
            now=clock(),
        )
        return MemorySelectionOutcome(
            final_selection=fallback, numbering=numbering,
            cursor_table=cursor_table, step_count=step_index - 1,
        )
