"""负责崩溃恢复时从已落库的 `recall_steps` 安全重建选材对话历史。

严格区分历史上每条工具调用的执行状态：
- `ERROR`（混合交卷拒绝、超时截断、校验失败）：不重跑，原样恢复错误反馈；
- `PENDING` 混合交卷批次：按原规则整批拒绝并回写数据库；
- `OK` / `FALLBACK`：确定性重建载荷与编号/游标推进，保留原状态摘要；
- `PENDING` 普通调用：补执行并回写修复后的步骤。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

from shared.llm import LlmMessage, LlmToolCall

from features.recall.domain.context import RecallExecutionContext
from features.recall.domain.cursor import RecallCursorTable
from features.recall.domain.execution import (
    SelectionLoopResult,
    RecallToolExecution,
    ToolExecutionStatus,
)
from ..domain.execution import MemoryToolContext
from ..domain.numbering import MemoryNumbering
from ..domain.progress import MemoryBranchProgress
from ..domain.selection import MemoryFinalSelection
from ..domain.tools import MemoryRecallTool
from features.recall.recall_progress_service import RecallProgressService
from ..tools.executor import MemoryToolExecutor
from .messages import SelectionMessageBuilder


class SelectionHistoryReplayer:
    """从持久化步骤表恢复选材多轮消息、编号表、短游标表与未完成工具。"""

    def __init__(
        self,
        *,
        tool_executor: MemoryToolExecutor,
        progress_service: RecallProgressService,
    ) -> None:
        """注入工具执行器与进度服务。

        Args:
            tool_executor: 五个选材工具的统一执行器。
            progress_service: 回写补执行步骤与终选状态。
        """
        self._tool_executor = tool_executor
        self._progress_service = progress_service

    async def replay(
        self,
        *,
        context: RecallExecutionContext,
        branch_progress: MemoryBranchProgress,
        messages: list[LlmMessage],
        numbering: MemoryNumbering,
        cursor_table: RecallCursorTable,
        clock: Callable[[], datetime],
    ) -> SelectionLoopResult[MemoryBranchProgress]:
        """按已保存的 `recall_steps` 顺序重建对话历史并补跑未完成工具。

        Args:
            context: 整次召回各分支共用的只读执行上下文。
            branch_progress: 当前长期记忆分支已落库的进度快照。
            messages: 待追加重建历史的消息列表（原地追加）。
            numbering: 首屏预查后的编号表。
            cursor_table: 首屏预查后的短游标表。
            clock: 当前时间回调。

        Returns:
            含最新编号表、游标和交卷结果的分支进度，以及下一步序号。
        """
        memory_progress = branch_progress
        if not memory_progress.steps:
            return SelectionLoopResult(
                progress=replace(memory_progress, numbering=numbering, cursor_table=cursor_table),
                next_step_index=1,
            )

        max_step_index = 0
        for saved_step in memory_progress.steps:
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
                # 模型只回复了正文，重放时也要恢复当时的纠错提示。
                reminder = (
                    SelectionMessageBuilder.SUBMISSION_REMINDER
                    if saved_step.submission_only else SelectionMessageBuilder.EXPLORATION_REMINDER
                )
                messages.append(LlmMessage(role="user", content=reminder))
                continue

            had_pending = bool(saved_step.pending_tool_executions())
            replayed_tool_executions: list[RecallToolExecution] = []
            replayed_selection: MemoryFinalSelection | None = None

            has_finish_in_step = any(
                execution.tool_name == MemoryRecallTool.FINISH_SELECTION.value
                for execution in saved_step.tool_executions
            )
            if has_finish_in_step and len(saved_step.tool_executions) > 1:
                if had_pending:
                    rejected = SelectionMessageBuilder.reject_mixed_batch(tool_calls, messages)
                    replayed_tool_executions.extend(rejected)
                else:
                    for execution in saved_step.tool_executions:
                        replayed_tool_executions.append(execution)
                        messages.append(LlmMessage(
                            role="tool",
                            content=json.dumps(
                                SelectionMessageBuilder.build_saved_error_payload(execution),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                            tool_call_id=execution.tool_call_id,
                        ))
            else:
                for execution, call in zip(saved_step.tool_executions, tool_calls):
                    if execution.status is ToolExecutionStatus.ERROR:
                        replayed_tool_executions.append(execution)
                        messages.append(LlmMessage(
                            role="tool",
                            content=json.dumps(
                                SelectionMessageBuilder.build_saved_error_payload(execution),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                            tool_call_id=call.id,
                        ))
                        continue

                    tool_context = MemoryToolContext(
                        character_id=context.character_id,
                        snapshot_version=context.snapshot_version,
                        numbering=numbering,
                        cursor_table=cursor_table,
                        user_appellation=context.user_appellation,
                    )
                    outcome = await self._tool_executor.execute(
                        tool_context,
                        tool_call_id=call.id,
                        tool_name=call.name,
                        raw_arguments=call.arguments,
                    )
                    numbering = outcome.item_numbering
                    cursor_table = outcome.cursor_table
                    replayed_tool_executions.append(
                        outcome.tool_execution if execution.status is None else execution
                    )
                    messages.append(LlmMessage(
                        role="tool",
                        content=json.dumps(
                            outcome.to_model_payload(), ensure_ascii=False, separators=(",", ":"),
                        ),
                        tool_call_id=call.id,
                    ))
                    if outcome.final_selection is not None:
                        replayed_selection = outcome.final_selection

            if had_pending:
                repaired_step = saved_step.with_executions(tuple(replayed_tool_executions))
                memory_progress = memory_progress.with_step(
                    repaired_step,
                    numbering=numbering,
                    cursor_table=cursor_table,
                )

            # 重放交卷和正常交卷采用同一套规则。已完成的步骤无需再写一遍。
            if replayed_selection is not None:
                memory_progress = replace(memory_progress, numbering=numbering, cursor_table=cursor_table)
                memory_progress = memory_progress.with_selection(final_selection=replayed_selection)

            if had_pending:
                await self._progress_service.save_selection_step(
                    context, repaired_step, memory_progress.to_branch_progress(), now=clock(),
                )
            elif replayed_selection is not None:
                await self._progress_service.save_branch_progress(
                    context.recall_id, execution_epoch=context.execution_epoch,
                    branch_progress=memory_progress.to_branch_progress(), now=clock(),
                )

            if replayed_selection is not None:
                return SelectionLoopResult(progress=memory_progress, next_step_index=max_step_index + 1)

        # 重放已完成工具也可能重新分配编号，下一步必须沿用重放后的表。
        return SelectionLoopResult(
            progress=replace(memory_progress, numbering=numbering, cursor_table=cursor_table),
            next_step_index=max_step_index + 1,
        )
