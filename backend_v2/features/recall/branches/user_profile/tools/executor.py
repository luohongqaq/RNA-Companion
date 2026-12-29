"""执行用户画像栏目查询和交卷提交，逐个回填工具结果并生成可持久化执行记录。

短游标绑定快照和栏目。探索阶段、强制交卷阶段与崩溃恢复重放共用同一套单次工具执行逻辑。
"""

from __future__ import annotations

import json
from functools import partial
from collections.abc import Callable
from datetime import datetime
from typing import Any

from shared.llm import LlmMessage, LlmToolCall

from features.recall.config import RecallConfig
from features.recall.selection.tool_runner import run_selection_tool
from features.recall.domain.context import RecallExecutionContext
from features.recall.domain.cursor import RecallCursorTable
from features.recall.domain.execution import RecallToolExecution, StepToolResult, ToolExecutionStatus
from ..domain.numbering import UserProfileNumbering
from ..domain.selection import UserProfileFinalSelection
from ..domain.tools import (
    FinishUserProfileSelectionArguments,
    ReadUserProfileCategoryArguments,
    UserProfileRecallTool,
)
from ..input_processor import ListSnapshotUserProfiles
from .definitions import UserProfileToolDefinitions
from .finish_handler import FinishUserProfileSelectionToolHandler
from .read_category_handler import ReadCategoryToolHandler


class UserProfileToolExecutor:
    """管理用户画像选材单次与批量工具调用的分页、编号、交卷校验及结果摘要。"""

    def __init__(self, list_user_profiles: ListSnapshotUserProfiles, config: RecallConfig) -> None:
        """绑定画像目录读取能力和条数限制。"""
        self._read_category = ReadCategoryToolHandler(list_user_profiles, config.user_profile_category_page_size)
        self.finish = FinishUserProfileSelectionToolHandler(config.user_profile_selection_max_items)

    async def execute_one(
        self,
        *,
        character_id: str,
        snapshot_version: int,
        tool_call_id: str,
        tool_name: str,
        raw_arguments: str,
        numbering: UserProfileNumbering,
        cursor_table: RecallCursorTable,
    ) -> tuple[
        RecallToolExecution,
        dict[str, Any],
        UserProfileFinalSelection | None,
        UserProfileNumbering,
        RecallCursorTable,
    ]:
        """执行单次用户画像工具调用，返回轻量执行记录、模型可见载荷及最新状态。"""
        recorded_arguments = RecallToolExecution.parse_recorded_arguments(raw_arguments)
        try:
            arguments = UserProfileToolDefinitions.parse_arguments(tool_name, raw_arguments)
        except ValueError as exc:
            error_text = f"工具参数无效：{exc}"
            return (
                RecallToolExecution(
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    arguments=recorded_arguments,
                    status=ToolExecutionStatus.ERROR,
                    result_brief=error_text,
                ),
                {"errors": [error_text]},
                None,
                numbering,
                cursor_table,
            )

        if isinstance(arguments, ReadUserProfileCategoryArguments):
            page, numbering, cursor_table = await self._read_category.execute(
                character_id=character_id,
                snapshot_version=snapshot_version,
                arguments=arguments,
                numbering=numbering,
                cursor_table=cursor_table,
            )
            payload = page.to_payload()
            if page.errors:
                status = ToolExecutionStatus.ERROR
                brief = "；".join(page.errors)
            else:
                status = ToolExecutionStatus.OK
                brief = f"读取栏目 {arguments.category.value} 返回 {len(page.items)} 条画像"
            return (
                RecallToolExecution(
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    arguments=recorded_arguments,
                    status=status,
                    result_brief=brief,
                ),
                payload,
                None,
                numbering,
                cursor_table,
            )

        if isinstance(arguments, FinishUserProfileSelectionArguments):
            receipt, final_selection = self.finish.execute(arguments, numbering)
            payload = {"accepted": receipt.accepted, "errors": list(receipt.errors)}
            if final_selection is not None:
                status = ToolExecutionStatus.OK
                brief = f"交卷通过（{final_selection.reason.value}，选中 {len(final_selection.selected)} 条）"
            else:
                status = ToolExecutionStatus.ERROR
                brief = "；".join(receipt.errors) or "用户画像交卷校验未通过"
            return (
                RecallToolExecution(
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    arguments=recorded_arguments,
                    status=status,
                    result_brief=brief,
                ),
                payload,
                final_selection,
                numbering,
                cursor_table,
            )

        error_text = f"不支持的用户画像工具：{tool_name}"
        return (
            RecallToolExecution(
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                arguments=recorded_arguments,
                status=ToolExecutionStatus.ERROR,
                result_brief=error_text,
            ),
            {"errors": [error_text]},
            None,
            numbering,
            cursor_table,
        )

    async def execute_step_tools(
        self,
        *,
        context: RecallExecutionContext,
        tool_calls: tuple[LlmToolCall, ...],
        numbering: UserProfileNumbering,
        cursor_table: RecallCursorTable,
        messages: list[LlmMessage],
        clock: Callable[[], datetime],
    ) -> StepToolResult[UserProfileNumbering, UserProfileFinalSelection]:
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
        final_selection: UserProfileFinalSelection | None = None
        cutoff_during_tools = False
        step_rejections = 0

        for call_index, call in enumerate(tool_calls):
            is_finish_call = call.name == UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION.value
            # 限制单次栏目读取，给强制交卷留下时间。
            remaining = None if is_finish_call else context.remaining_search_seconds(now=clock())
            execute = partial(
                self.execute_one, character_id=context.character_id,
                snapshot_version=context.snapshot_version, tool_call_id=call.id,
                tool_name=call.name, raw_arguments=call.arguments,
                numbering=numbering, cursor_table=cursor_table,
            )
            result = await run_selection_tool(execute, tool_name=call.name, remaining_seconds=remaining)
            if result is None:
                cutoff_during_tools = True
                cutoff_msg = "本轮搜索时间已耗尽，跳过剩余栏目读取，请立即交卷。"
                for skipped_call in tool_calls[call_index:]:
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

            execution, payload, maybe_selection, numbering, cursor_table = result
            completed_executions.append(execution)
            messages.append(LlmMessage(
                role="tool",
                content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                tool_call_id=call.id,
            ))
            if is_finish_call:
                if maybe_selection is not None:
                    final_selection = maybe_selection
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
