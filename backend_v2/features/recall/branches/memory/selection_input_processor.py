"""整理长期记忆选材模型的首轮输入。

预查服务提供查询结果、时间基准和近期选材记录。这里负责提示词字段与页面序列化，
不执行查询，也不推进分支进度。
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from pydantic import TypeAdapter

from shared.time import BackendTime
from features.recall.config import RecallConfig
from features.recall.domain.context import RecallExecutionContext
from features.recall.domain.progress import RecallTurnHistory
from .domain.preparation import MemoryPreflightOutcome, MemorySelectionInput, PreflightQueryInput
from .domain.selection import MemoryFinalSelection
from .domain.tools import MemoryRecallTool, RecallPage

_PAGE_ADAPTER = TypeAdapter(RecallPage)


class MemorySelectionInputProcessor:
    """为查询生成和选材提供一致的时间字段及首屏材料。"""

    def __init__(self, config: RecallConfig) -> None:
        """保存选材数量与页面预算配置。"""
        self._config = config

    def build_query_input(
        self, context: RecallExecutionContext, template: str, anchored_at: datetime,
    ) -> PreflightQueryInput:
        """生成查询与选材共用的对话材料，保证两次调用看到同一个时间基准。

        Args:
            context: 当前对话与角色。
            template: 查询生成指令。
            anchored_at: 首屏时间基准。

        Returns:
            含查询指令、公共材料及超时时间的请求。
        """
        return PreflightQueryInput(
            system_prompt=context.render_user_name(template),
            payload={
                "CHARACTER_CONTEXT": context.character_background,
                "CHAT_CONTEXT": context.format_chat_context(),
                "CURRENT_INPUT": context.format_current_input(),
                **self.format_time_fields(anchored_at),
            },
            timeout_seconds=self._config.query_generation_timeout_seconds,
        )

    def build_selection_input(
        self, context: RecallExecutionContext, preflight: MemoryPreflightOutcome, *,
        system_prompt: str, anchored_at: datetime, query_input: PreflightQueryInput,
        recent_turn_histories: Sequence[RecallTurnHistory], search_seconds: float,
    ) -> MemorySelectionInput:
        """把首屏与查询生成时使用的同一份对话材料交给选材模型。

        Args:
            context: 本轮角色和对话上下文。
            preflight: 查询词、首屏、编号表与覆盖范围。
            system_prompt: 已替换角色称呼的选材指令。
            anchored_at: 首屏时间基准。
            query_input: 查询阶段已整理的对话和时间材料。
            recent_turn_histories: 已采用回合的选材记录。
            search_seconds: 剩余检索秒数。

        Returns:
            可直接启动选材循环的输入。
        """
        prefetch_page = preflight.prefetch_page
        initial_payload: dict[str, Any] = {
            **query_input.payload,
            "MEMORY_TIME_COVERAGE": preflight.coverage_summary,
            "RECENT_SELECTIONS": self._format_recent_selections(recent_turn_histories),
            "POLICY": {
                "search_remaining_seconds": round(search_seconds, 2),
                "finish_selection_max_items": self._config.finish_selection_max_items,
                "page_token_budget": self._config.page_token_budget,
            },
        }
        if prefetch_page is not None:
            initial_payload["PREFETCH"] = _PAGE_ADAPTER.dump_python(
                prefetch_page, mode="json", exclude_none=True,
            )

        return MemorySelectionInput(
            system_prompt=system_prompt,
            initial_payload=initial_payload,
            preflight=preflight,
            anchored_at=anchored_at,
            user_appellation=context.user_appellation,
        )

    @staticmethod
    def format_time_fields(anchored_at: datetime) -> dict[str, str]:
        """将统一时间锚点格式化为模型约定的三个时间字段。

        Args:
            anchored_at: 本轮固定的 UTC 时间。

        Returns:
            包含 `NOW`、`BACKEND_LOCAL_DATE` 和 `BACKEND_UTC_OFFSET` 的字典。
        """
        local_time = BackendTime.local(anchored_at)
        return {
            "NOW": BackendTime.utc(anchored_at).isoformat(),
            "BACKEND_LOCAL_DATE": local_time.date().isoformat(),
            "BACKEND_UTC_OFFSET": local_time.strftime("%z"),
        }

    @staticmethod
    def _format_recent_selections(
        histories: Sequence[RecallTurnHistory],
    ) -> list[dict[str, Any]]:
        """将最近最多 3 个已采用回合的召回轨迹格式化为 `RECENT_SELECTIONS`。

        历史备忘中不暴露旧回合临时编号，并显式附带 `next_turn_hint` 交接笔记，
        帮助本轮模型沿用已有线索或避开上一轮已证实无效的方向。

        Args:
            histories: 按时间从旧到新排列的近期回合召回历史。

        Returns:
            结构化的历史选材备忘列表。
        """
        formatted: list[dict[str, Any]] = []
        for history in histories[-3:]:
            # 只保留查阅类工具轨迹，过滤掉 finish_selection，避免与外层 selected/next_turn_hint 重复。
            tool_traces = [
                {
                    "tool": execution.tool_name,
                    "arguments": execution.arguments,
                    "status": execution.status.value if execution.status else "pending",
                    "brief": execution.result_brief,
                }
                for step in history.steps
                for execution in step.tool_executions
                if execution.tool_name != MemoryRecallTool.FINISH_SELECTION.value
            ]
            selected_notes = []
            unresolved: list[str] = []
            next_turn_hint = ""
            if history.selection_payload is not None:
                final_selection = MemoryFinalSelection.from_dict(history.selection_payload)
                selected_notes = [
                    {"kind": item.kind.value, "reason": item.reason}
                    for item in final_selection.selected
                ]
                unresolved = list(final_selection.unresolved)
                next_turn_hint = final_selection.next_turn_hint

            record: dict[str, Any] = {
                "reason": history.reason.value if history.reason else None,
                "tools": tool_traces,
                "selected": selected_notes,
                "unresolved": unresolved,
            }
            if next_turn_hint:
                record["next_turn_hint"] = next_turn_hint
            formatted.append(record)
        return formatted
