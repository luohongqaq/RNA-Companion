"""在线记忆召回各阶段共用的输入组装与正式材料预处理子包。

`base.py` 统一对话历史、本轮输入与称呼占位符格式化规则；
`context.py` 负责加载角色资料、对话上下文与前驱摘要，拼装各分支共用的执行上下文；
`summary.py` 负责总结阶段的正式记忆正文装填、自动附带去重日记与输入载荷构建。
"""

from .base import RecallContextFormatter
from .context import (
    GetTurnContext,
    ReadCharacterProfile,
    ReadPredecessorSummary,
    RecallContextInputProcessor,
)
from .summary import (
    ReadSnapshotDaily,
    ReadSnapshotDailyByDate,
    ReadSnapshotEventCard,
    ReadSnapshotTopic,
    ReadSnapshotUserProfile,
    RecallSummaryInputProcessor,
)

__all__ = [
    "GetTurnContext",
    "ReadCharacterProfile",
    "ReadPredecessorSummary",
    "ReadSnapshotDaily",
    "ReadSnapshotDailyByDate",
    "ReadSnapshotEventCard",
    "ReadSnapshotTopic",
    "ReadSnapshotUserProfile",
    "RecallContextFormatter",
    "RecallContextInputProcessor",
    "RecallSummaryInputProcessor",
]
