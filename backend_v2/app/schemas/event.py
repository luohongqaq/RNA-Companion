"""定义事件补读和 SSE 数据帧共用的公开响应字段。

响应模型按属性读取对话事件。所属对话由路由路径确定，正文只包含事件标识、
回合、消息、类型、载荷和时间。分页游标由补读路由计算。
"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class ConversationEventResponse(BaseModel):
    """一条事件。

    Attributes:
        event_id: 单调递增的事件标识，兼作续传游标。
        turn_id: 关联回合标识；不适用时为 None。
        message_id: 关联消息标识；不适用时为 None。
        kind: 事件类型名称。
        payload: 与事件类型对应的 JSON 载荷字典。
        created_at: 事件发生时间。
    """

    model_config = ConfigDict(from_attributes=True)

    event_id: int
    turn_id: str | None
    message_id: str | None
    kind: str
    payload: dict[str, Any]
    created_at: datetime


class ConversationEventPageResponse(BaseModel):
    """一页事件，按标识递增。

    Attributes:
        items: 本页事件列表。
        next_cursor: 下一次补读使用的游标；无更多事件时为 None。
    """

    items: list[ConversationEventResponse]
    next_cursor: int | None
