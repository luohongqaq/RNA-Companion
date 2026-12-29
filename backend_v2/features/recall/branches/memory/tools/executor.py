"""统一解析并分发五个选材工具调用，产出模型响应与可持久化的步骤记录。

由 `MemorySelectionService` 与 `SelectionHistoryReplayer` 调用。本组件负责：
1. 用 `MemoryToolDefinitions.parse_arguments()` 解析并校验单次工具参数；
2. 按工具名从 `_handlers` 映射表直接取出对应处理器执行；
3. 将参数错误、游标不匹配、目标不存在等业务可纠正错误包装成模型可读的 `errors`，
   保证单次工具参数失误不会导致整轮召回崩溃；
4. 统一产出 `ToolExecutionOutcome`（含模型可见结果、更新后的编号/游标表和轻量 `RecallToolExecution`）。
"""

from __future__ import annotations

from shared.errors import InvalidInputError, NotFoundError

from ..domain.execution import (
    MemoryToolContext,
    RecallToolExecution,
    ToolExecutionOutcome,
    ToolExecutionStatus,
)
from ..domain.tools import RecallPage, MemoryRecallTool
from features.recall.domain.selection import SelectionReceipt
from .base import MemoryToolHandler
from .definitions import MemoryToolDefinitions
from .expand_handler import ExpandToolHandler
from .finish_handler import FinishSelectionToolHandler
from .keyword_search_handler import KeywordSearchToolHandler
from .list_handler import ListToolHandler
from .semantic_search_handler import SemanticSearchToolHandler


class MemoryToolExecutor:
    """在线记忆召回五个选材工具的统一分发与执行门面。"""

    def __init__(
        self,
        *,
        semantic_search_handler: SemanticSearchToolHandler,
        keyword_search_handler: KeywordSearchToolHandler,
        list_handler: ListToolHandler,
        expand_handler: ExpandToolHandler,
        finish_handler: FinishSelectionToolHandler,
    ) -> None:
        """注入五个选材工具处理器并建立按工具名直接分发的映射表。

        Args:
            semantic_search_handler: `semantic_search` 与首屏预查处理器。
            keyword_search_handler: `keyword_search` 处理器。
            list_handler: `list` 处理器。
            expand_handler: `expand` 处理器。
            finish_handler: `finish_selection` 校验处理器。
        """
        self._handlers: dict[MemoryRecallTool, MemoryToolHandler] = {
            MemoryRecallTool.SEMANTIC_SEARCH: semantic_search_handler,
            MemoryRecallTool.KEYWORD_SEARCH: keyword_search_handler,
            MemoryRecallTool.LIST: list_handler,
            MemoryRecallTool.EXPAND: expand_handler,
            MemoryRecallTool.FINISH_SELECTION: finish_handler,
        }

    async def execute(
        self,
        context: MemoryToolContext,
        *,
        tool_call_id: str,
        tool_name: str,
        raw_arguments: str,
    ) -> ToolExecutionOutcome:
        """解析并执行一次模型提出的工具调用，返回模型可见结果与轻量步骤记录。

        Args:
            context: 本次召回固定的角色、快照版本和当前编号表。
            tool_call_id: 模型协议中的单次工具调用标识。
            tool_name: 模型请求的工具名称。
            raw_arguments: 模型输出的原始参数 JSON 字符串。

        Returns:
            包含模型响应、更新后编号表、轻量步骤记录及可选最终选材的 `ToolExecutionOutcome`。
        """
        # 1. 先构造待填入结果的工具调用记录，确保即使后续参数解析失败也能在步骤表留痕。
        pending_tool_execution = RecallToolExecution(
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            arguments=RecallToolExecution.parse_recorded_arguments(raw_arguments),
        )
        is_finish_tool = tool_name == MemoryRecallTool.FINISH_SELECTION.value

        # 2. 按工具名解析并校验参数，失败时返回可纠正的错误提示给模型。
        try:
            tool = MemoryRecallTool(tool_name)
            arguments = MemoryToolDefinitions.parse_arguments(tool_name, raw_arguments)
        except ValueError as exc:
            return self._error_outcome(
                pending_tool_execution,
                context,
                is_finish=is_finish_tool,
                error_message=f"参数无效：{exc}",
            )

        # 3. 按工具名直接查表取出对应处理器执行，捕获可纠正的业务错误（如游标失效、日期无日记）。
        handler = self._handlers[tool]
        try:
            return await handler.run(context, arguments, pending_tool_execution)
        except (InvalidInputError, NotFoundError) as exc:
            return self._error_outcome(
                pending_tool_execution,
                context,
                is_finish=is_finish_tool,
                error_message=str(exc),
            )

    @staticmethod
    def _error_outcome(
        pending_tool_execution: RecallToolExecution,
        context: MemoryToolContext,
        *,
        is_finish: bool,
        error_message: str,
    ) -> ToolExecutionOutcome:
        """将可纠正的校验或查询错误封装为模型可读响应和 `ERROR` 轻量记录。

        Args:
            pending_tool_execution: 尚未填入结果的工具调用记录。
            context: 当前工具执行上下文。
            is_finish: 是否为 `finish_selection` 工具调用。
            error_message: 面向模型的具体纠正说明。

        Returns:
            带错误提示且不改变编号表的 `ToolExecutionOutcome`。
        """
        execution = pending_tool_execution.with_result(
            status=ToolExecutionStatus.ERROR,
            result_brief=error_message,
        )
        if is_finish:
            return ToolExecutionOutcome(
                tool_execution=execution,
                item_numbering=context.numbering,
                cursor_table=context.cursor_table,
                receipt=SelectionReceipt(accepted=False, errors=(error_message,)),
            )
        return ToolExecutionOutcome(
            tool_execution=execution,
            item_numbering=context.numbering,
            cursor_table=context.cursor_table,
            result_page=RecallPage(errors=(error_message,)),
        )
