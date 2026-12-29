"""给两路选材模型追加本次调用的时间与条数限制。

每次只更新发给模型的副本，避免旧时间提示混入历史记录。
"""

import json
from collections.abc import Sequence

from shared.llm import LlmMessage


class SelectionBudget:
    """按分支配置生成预算消息。"""

    @staticmethod
    def append_to(
        messages: Sequence[LlmMessage], *, remaining_seconds: float, max_items: int,
        submission_only: bool, reminder: str,
    ) -> tuple[LlmMessage, ...]:
        """附加本次调用的剩余时间，强制交卷时追加该分支的工具指令。

        Args:
            messages: 不含临时预算提示的历史消息。
            remaining_seconds: 还可用于搜索的秒数。
            max_items: 本分支允许提交的条数。
            submission_only: 是否仅允许提交。
            reminder: 该分支的交卷指令。

        Returns:
            可直接发送的消息副本。
        """
        budget_payload = {
            "POLICY_UPDATE": {
                "search_remaining_seconds": round(max(0.0, remaining_seconds), 1),
                "submission_only": submission_only,
                "max_selected_items": max_items,
            },
        }
        appended = [
            *messages,
            LlmMessage("user", json.dumps(budget_payload, ensure_ascii=False, separators=(",", ":"))),
        ]
        if submission_only:
            appended.append(LlmMessage("user", reminder))
        return tuple(appended)
