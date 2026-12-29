"""定义打开对话、列出对话和读取摘要的公开结果。

仓储在同一事务中确定对话和新建标记，路由据此选择响应状态码。
列表与详情共用摘要，当前窗口和最近消息时间由查询脚本一并读取。
"""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Conversation:
    """一条对话的身份：属于哪个角色、什么时候开的。

    一个角色可以有多条，同时只有一条没归档；归档信息和当前窗口在
    ConversationSummary 里。

    Attributes:
        conversation_id: 对话唯一标识。
        character_id: 对话所属角色标识。
        created_at: 对话创建 UTC 时间。
    """

    conversation_id: str
    character_id: str
    created_at: datetime


@dataclass(frozen=True)
class OpenConversationResult:
    """打开对话的结果，created 仅在本次请求新建对话时为真。

    Attributes:
        conversation: 当前打开或新建的对话身份信息。
        created: 是否为本次请求新建的对话。
    """

    conversation: Conversation
    created: bool


@dataclass(frozen=True)
class ConversationSummary:
    """对话列表的一项：在不在用、当前窗口在哪、最近一次说话是什么时候。

    Attributes:
        conversation_id: 对话标识。
        character_id: 所属角色。
        created_at: 开这条对话的时间。
        sealed_at: 归档时间；None 表示还在用。
        current_window_id: 正在推进的窗口；归档的对话没有。
        last_message_at: 最近一条消息的时间；还没说过话时为 None。
    """

    conversation_id: str
    character_id: str
    created_at: datetime
    sealed_at: datetime | None
    current_window_id: str | None
    last_message_at: datetime | None
