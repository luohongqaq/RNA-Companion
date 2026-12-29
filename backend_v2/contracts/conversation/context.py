"""回合历史、当前输入和前驱窗口。

对话仓储按窗口边界读取已完成历史和当前输入。回复模块收到前驱标识后
按需取得摘要，摘要正文与模型输入格式由回复模块管理。
"""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class ContextMessage:
    """一次生成要读的一条消息。

    Attributes:
        role: user 或 character。
        content: 正文。
        created_at: 落库时间（UTC）；提示词里按本机时区显示到分钟。
    """

    role: str
    content: str
    created_at: datetime | None = None


@dataclass(frozen=True)
class ConversationContext:
    """某一回合的上下文：已完成回合的历史与当前回合的输入。

    history 只包含已经完成的回合，并且已经按窗口接续排除进过摘要的原文：
    上一个窗口里由后继继承的那几轮在最前面，后面是这个窗口自己的回合。

    Attributes:
        history: 之前的消息，从旧到新。
        current_input: 当前回合用户说的话，从旧到新。
        predecessor_window_id: 这个窗口接着哪个窗口；第一个窗口为 None。
    """

    history: tuple[ContextMessage, ...]
    current_input: tuple[ContextMessage, ...]
    predecessor_window_id: str | None = None
