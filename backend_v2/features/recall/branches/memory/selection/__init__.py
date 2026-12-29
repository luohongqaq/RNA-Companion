"""选材 Agent 的多轮消息组织与崩溃重放内部子包。

由 `MemorySelectionService` 协调调用：`messages.py` 负责多轮消息协议与错误反馈构造，
`replay.py` 负责从持久化步骤表重建对话历史并安全补跑未完成工具。
"""

from .messages import SelectionMessageBuilder
from .replay import SelectionHistoryReplayer

__all__ = [
    "SelectionHistoryReplayer",
    "SelectionMessageBuilder",
]
