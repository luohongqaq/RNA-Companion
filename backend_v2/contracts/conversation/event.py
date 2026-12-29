"""定义对话事件及其业务类型，供事件补读与实时订阅共用。

回复和窗口事务写入事件，仓储读取后按事件标识递增返回。调用方将标识作为
续传游标，按事件类型解释载荷。HTTP 字段筛选和 SSE 帧编码由应用层负责。
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any


class ConversationEventKind(StrEnum):
    """一条事件的类型，同时就是 SSE 的 event 名。

    库里有一份 CHECK 约束兜底，这里是代码侧的同一份清单：写错类型会在构造时
    立刻报错，而不是等到前端收到一个不认识的事件名。
    """

    REPLY_COMPLETED = "reply_completed"
    REPLY_FAILED = "reply_failed"
    REPLY_CANCELLED = "reply_cancelled"
    # 窗口已经换到下一段（带摘要或只带尾部），前端可以重发被挡下的消息。
    HANDOFF_READY = "handoff_ready"
    # 这次交接带不走任何内容：窗口留在原地，等下次完整轮再判断。
    HANDOFF_FAILED = "handoff_failed"


@dataclass(frozen=True)
class ConversationEvent:
    """一条已写入的对话事件。

    event_id 单调递增，直接当续传游标：客户端记住收到的最后一个 id，
    重连时带回来就能补上中间漏掉的。

    Attributes:
        event_id: 事件标识，也是游标。
        conversation_id: 所属对话。
        turn_id: 相关回合。
        message_id: 相关消息。
        kind: 事件类型，见 ConversationEventKind。
        payload: 与事件类型对应的内容，调用方按只读数据使用。
        created_at: 发生时间。
    """

    event_id: int
    conversation_id: str
    turn_id: str | None
    message_id: str | None
    kind: ConversationEventKind
    payload: dict[str, Any]
    created_at: datetime
