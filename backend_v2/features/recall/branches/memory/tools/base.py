"""定义选材工具处理器的公共抽象基类与共享辅助能力。

`MemoryToolHandler` 统一约束五个选材工具处理器的执行入口 `run()`，
并沉淀查阅类处理器共用的短游标（`c1`、`c2`...）签发与校验、剩余导航预览组装和配置持有，
避免在每个处理器中重复编写游标校验与预览降级代码。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from typing import Any

from shared.tokens import TokenCounter

from features.recall.config import RecallConfig
from features.recall.domain.cursor import RecallCursorTable
from ..domain.execution import MemoryToolContext, RecallToolExecution, ToolExecutionOutcome
from ..domain.tools import MemoryPreview, RemainingMaterials
from .budget import RecallTextBudget


class MemoryToolHandler(ABC):
    """所有选材工具处理器的公共基类。"""

    def __init__(
        self,
        *,
        counter: TokenCounter | None = None,
        config: RecallConfig | None = None,
    ) -> None:
        """初始化可选的本地分词计数器与召回预算配置。

        Args:
            counter: 选材模型使用的本地分词计数器（无需计数的处理器可省略）。
            config: 单页预算与终选额度配置，省略时使用默认值。
        """
        self._counter = counter
        self._config = config or RecallConfig()

    @abstractmethod
    async def run(
        self,
        context: MemoryToolContext,
        arguments: Any,
        pending_tool_execution: RecallToolExecution,
    ) -> ToolExecutionOutcome:
        """执行单次工具调用并返回模型可见结果与轻量步骤记录。

        Args:
            context: 本次召回固定的角色、快照版本、临时编号表和短游标表。
            arguments: 已通过协议校验的该工具参数对象。
            pending_tool_execution: 尚未填入执行结果的工具调用基础记录。

        Returns:
            包含模型响应、更新后编号表、短游标表及轻量步骤记录的 `ToolExecutionOutcome`。
        """

    @staticmethod
    def issue_cursor(
        cursor_table: RecallCursorTable,
        *,
        cursor_kind: str,
        snapshot_version: int,
        query_binding: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> tuple[str, RecallCursorTable]:
        """签发本轮极短的游标代号（`c1`、`c2`...）并记录绑定的查询条件与续读位置。

        Args:
            cursor_table: 当前轮次的短游标表。
            cursor_kind: 游标类型标记（例如 `semantic_search`、`expand_slice`）。
            snapshot_version: 本轮固定的记忆目录快照版本。
            query_binding: 当前请求的核心查询条件，用于翻页时核对条件未被篡改。
            payload: 实际的续读位置（例如已展示材料的标识、偏移量或字符切片位置）。

        Returns:
            `(短游标代号, 更新后的 RecallCursorTable)`。
        """
        return cursor_table.issue(
            cursor_kind=cursor_kind,
            snapshot_version=snapshot_version,
            query_binding=query_binding,
            payload=payload,
        )

    @staticmethod
    def resolve_cursor(
        cursor_table: RecallCursorTable,
        cursor_id: str,
        *,
        cursor_kind: str,
        snapshot_version: int,
        query_binding: Mapping[str, Any],
    ) -> dict[str, Any]:
        """按短游标查找续读位置并核对工具类型、快照版本和查询条件是否一致。

        Args:
            cursor_table: 当前轮次的短游标表。
            cursor_id: 模型传回的短游标（如 `"c1"`）。
            cursor_kind: 期望的游标类型标记。
            snapshot_version: 本轮固定的记忆目录快照版本。
            query_binding: 当前请求的核心查询条件字典。

        Returns:
            通过校验的续读位置载荷字典。
        """
        return cursor_table.resolve(
            cursor_id,
            expected_kind=cursor_kind,
            expected_snapshot_version=snapshot_version,
            expected_query_binding=query_binding,
        )

    def build_remaining_materials(
        self,
        *,
        remaining_count: int,
        previews: Sequence[MemoryPreview],
        used_tokens: int,
    ) -> RemainingMaterials | None:
        """在当前页剩余 Token 预算内组装最多 3 条无编号导航预览。

        Args:
            remaining_count: 本次查询尚未展示的结果总数。
            previews: 按续读顺序排列的候选导航预览。
            used_tokens: 当前页正文已经消耗的 Token 数。

        Returns:
            有剩余结果时返回 `RemainingMaterials`，否则返回 None。
        """
        if self._counter is None:
            return None
        return RecallTextBudget.fit_remaining_previews(
            remaining_count,
            previews,
            self._counter,
            remaining_tokens=max(0, self._config.page_token_budget - used_tokens),
        )
