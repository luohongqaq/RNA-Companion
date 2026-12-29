"""窗口原文：对话自己读出来的值，供摘要等模块再投影。

对话仓储读取冻结点内的完整回合和继承材料，摘要协议由压缩模块负责。
"""

from dataclasses import dataclass
from datetime import date, datetime


@dataclass(frozen=True)
class SourceMessage:
    """窗口原文里的一条消息。

    Attributes:
        message_id: 消息标识。
        turn_id: 所属回合。
        message_seq: 回合内序号。
        role: 库里的角色名：user 或 character。
        content: 正文。
        visual: 角色回复的姿势与表情；用户消息为 None。
        created_at: 服务端时间（UTC）。
        local_date: 本机时区里的日期。
    """

    message_id: str
    turn_id: str
    message_seq: int
    role: str
    content: str
    visual: dict[str, str] | None
    created_at: datetime
    local_date: date


@dataclass(frozen=True)
class TurnSource:
    """窗口原文里的一个完整回合。

    Attributes:
        turn_id: 回合标识。
        window_id: 所属窗口。
        turn_seq: 窗口内序号。
        input_version: 冻结时的输入版本。
        user_messages: 这一轮用户发的全部消息。
        accepted_reply: 被采用的角色回复。
    """

    turn_id: str
    window_id: str
    turn_seq: int
    input_version: int
    user_messages: tuple[SourceMessage, ...]
    accepted_reply: SourceMessage


@dataclass(frozen=True)
class InheritedSource:
    """前驱窗口交给本窗的原文。

    Attributes:
        predecessor_window_id: 前驱窗口标识。
        through_seq: 前驱窗口最后一轮的序号。
        complete_turns: 前驱窗口的完整回合，从旧到新。
    """

    predecessor_window_id: str
    through_seq: int
    complete_turns: tuple[TurnSource, ...]


@dataclass(frozen=True)
class WindowSource:
    """一个窗口的原文、对话归属和前驱材料。

    Attributes:
        conversation_id: 所属对话。
        turns: 请求范围内的完整回合。
        inherited: 前驱窗口的材料；没有前驱时为 None。
    """

    conversation_id: str
    turns: tuple[TurnSource, ...]
    inherited: InheritedSource | None