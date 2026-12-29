"""执行 `finish_selection` 交卷校验并产出最终选材记录。

核对模型提交的每个编号均已在本轮 `MemoryNumbering` 中展示过、材料类型一致、
且总提交条数不超过配置的 `finish_selection_max_items`（默认 10 条）。
任何一项不合规时返回可纠正的 `SelectionReceipt(accepted=False, errors=...)`。
"""

from __future__ import annotations

from dataclasses import replace

from features.recall.config import RecallConfig
from ..domain.execution import MemoryToolContext, RecallToolExecution, ToolExecutionOutcome, ToolExecutionStatus
from ..domain.selection import MemoryFinalSelection
from features.recall.domain.selection import RecallReason
from ..domain.tools import FinishSelectionArguments, SelectedMemory, SelectionKind
from features.recall.domain.selection import SelectionReceipt
from .base import MemoryToolHandler

# 事件卡与主题日块均属具体事实日块，若模型填混两者类型且编号唯一有效，自动按编号表纠正。
_INTERCHANGEABLE_FACT_KINDS = frozenset({SelectionKind.EVENT, SelectionKind.TOPIC_DAY})


class FinishSelectionToolHandler(MemoryToolHandler):
    """校验模型提交的最终选材清单并生成 `SelectionReceipt` 与 `MemoryFinalSelection`。"""

    def __init__(self, *, config: RecallConfig | None = None) -> None:
        """绑定终选额度配置。

        Args:
            config: 包含 `finish_selection_max_items` 的召回配置，省略时采用默认值。
        """
        super().__init__(config=config)

    async def run(
        self,
        context: MemoryToolContext,
        arguments: FinishSelectionArguments,
        pending_tool_execution: RecallToolExecution,
    ) -> ToolExecutionOutcome:
        """核对终选参数与本轮编号表，返回交卷回执及可选最终选材记录。

        Args:
            context: 当前召回的角色、快照版本和临时编号表。
            arguments: 通过协议校验的交卷参数。
            pending_tool_execution: 尚未填入执行结果的当前工具调用记录。

        Returns:
            包含 `SelectionReceipt`、可选 `MemoryFinalSelection` 与轻量摘要的 `ToolExecutionOutcome`。
        """
        errors: list[str] = []

        # 1. 检查单轮提交条数是否超过终选数量上限。
        if len(arguments.selected) > self._config.finish_selection_max_items:
            errors.append(
                f"单轮最多提交 {self._config.finish_selection_max_items} 项材料，"
                f"当前提交了 {len(arguments.selected)} 项，请按重要程度精简。"
            )

        # 2. 逐项反查本轮编号表校验合法性，并在 event 与 topic_day 写混时自动纠正类型。
        corrected_selected, corrected_count, item_errors = self._validate_and_correct_selected_items(
            context, arguments.selected,
        )
        errors.extend(item_errors)

        # 3. 任一校验不通过时，汇总全部错误一次性反馈给模型纠正，不结束本轮召回。
        if errors:
            receipt = SelectionReceipt(accepted=False, errors=tuple(errors))
            return ToolExecutionOutcome(
                tool_execution=pending_tool_execution.with_result(
                    status=ToolExecutionStatus.ERROR,
                    result_brief=f"交卷校验未通过：{errors[0]}",
                ),
                item_numbering=context.numbering,
                cursor_table=context.cursor_table,
                receipt=receipt,
            )

        # 4. 全部校验通过，组装最终选材记录与跨回合交接提示供上游落库与总结。
        final_selection = MemoryFinalSelection(
            reason=RecallReason(arguments.reason_code.value),
            selected=tuple(corrected_selected),
            unresolved=arguments.unresolved,
            next_turn_hint=arguments.next_turn_hint.strip(),
            selection_summary=arguments.selection_summary.strip(),
        )
        receipt = SelectionReceipt(accepted=True)
        status = ToolExecutionStatus.FALLBACK if corrected_count > 0 else ToolExecutionStatus.OK
        brief = f"交卷通过（{final_selection.reason.value}，选中 {len(final_selection.selected)} 项）"
        if corrected_count > 0:
            brief = f"{brief}（已自动纠正 {corrected_count} 项事实类型）"
        return ToolExecutionOutcome(
            tool_execution=pending_tool_execution.with_result(
                status=status,
                result_brief=brief,
            ),
            item_numbering=context.numbering,
            cursor_table=context.cursor_table,
            receipt=receipt,
            final_selection=final_selection,
        )

    @staticmethod
    def _validate_and_correct_selected_items(
        context: MemoryToolContext,
        selected_items: tuple[SelectedMemory, ...],
    ) -> tuple[tuple[SelectedMemory, ...], int, list[str]]:
        """逐项核对编号是否已展示，并对 `event` / `topic_day` 混淆执行自动类型纠正。

        Args:
            context: 包含本轮临时编号表的工具执行上下文。
            selected_items: 模型提交的选材项元组。

        Returns:
            `(纠正后的选材元组, 自动纠正条数, 不可纠正的错误列表)`。
        """
        corrected_selected: list[SelectedMemory] = []
        corrected_count = 0
        errors: list[str] = []

        for item in selected_items:
            resolved = context.numbering.resolve(item.id)
            if resolved is None:
                errors.append(f"编号 #{item.id} 未在本轮展示过，不能提交。")
                continue
            if resolved.kind is not item.kind:
                if item.kind in _INTERCHANGEABLE_FACT_KINDS and resolved.kind in _INTERCHANGEABLE_FACT_KINDS:
                    corrected_selected.append(replace(item, kind=resolved.kind))
                    corrected_count += 1
                    continue
                errors.append(
                    f"编号 #{item.id} 的材料类型应为 {resolved.kind.value}，而不是 {item.kind.value}。"
                )
                continue
            corrected_selected.append(item)

        return tuple(corrected_selected), corrected_count, errors
