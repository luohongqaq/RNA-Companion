"""验证用户画像交卷结果。

正常搜索与强制交卷都只接受本轮已经展示的编号。
"""

from features.recall.domain.selection import RecallReason, SelectionReceipt
from ..domain.numbering import UserProfileNumbering
from ..domain.selection import UserProfileFinalSelection
from ..domain.tools import FinishUserProfileSelectionArguments


class FinishUserProfileSelectionToolHandler:
    """检查提交数量和编号，返回回执与通过校验的终选结果。"""

    def __init__(self, max_items: int) -> None:
        """固定本分支的提交数量上限。"""
        self._max_items = max_items

    def execute(
        self,
        arguments: FinishUserProfileSelectionArguments,
        numbering: UserProfileNumbering,
    ) -> tuple[SelectionReceipt, UserProfileFinalSelection | None]:
        """核对终选用户画像条数上限与编号合法性，返回交卷回执与可选终选记录。"""
        errors: list[str] = []
        if len(arguments.selected) > self._max_items:
            errors.append(
                f"单轮最多提交 {self._max_items} 条用户画像，"
                f"当前提交了 {len(arguments.selected)} 条，请按重要程度精简。"
            )
        for item in arguments.selected:
            if numbering.resolve(item.id) is None:
                errors.append(f"用户画像编号 #{item.id} 未在本轮展示过，不能提交。")
        if errors:
            return SelectionReceipt(accepted=False, errors=tuple(errors)), None

        final_selection = UserProfileFinalSelection(
            reason=RecallReason(arguments.reason_code.value),
            selected=arguments.selected,
            unresolved=arguments.unresolved,
            next_turn_hint=arguments.next_turn_hint.strip(),
            selection_summary=arguments.selection_summary.strip(),
        )
        return SelectionReceipt(accepted=True), final_selection
