"""定义进入对话的 HTTP 请求与响应。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class OpenConversationRequest(BaseModel):
    """按角色进入在用的对话。

    Attributes:
        character_id: 目标角色唯一标识。
    """

    model_config = ConfigDict(extra="forbid")

    character_id: str = Field(min_length=1, max_length=64)


class ConversationResponse(BaseModel):
    """对话的读视图。

    Attributes:
        conversation_id: 对话唯一标识。
        character_id: 所属角色标识。
        created_at: 对话创建时间。
    """

    conversation_id: str
    character_id: str
    created_at: datetime


class ConversationSummaryResponse(BaseModel):
    """对话列表项：在不在用、当前窗口在哪、最近一次说话在什么时候。

    Attributes:
        conversation_id: 对话唯一标识。
        character_id: 所属角色标识。
        created_at: 对话创建时间。
        sealed_at: 对话归档时间；仍在用时为 None。
        current_window_id: 当前正在推进的窗口标识；归档后为 None。
        last_message_at: 最近一条消息的时间；尚未说话时为 None。
    """

    conversation_id: str
    character_id: str
    created_at: datetime
    sealed_at: datetime | None
    current_window_id: str | None
    last_message_at: datetime | None


class ConversationListResponse(BaseModel):
    """一个角色的全部对话，从新到旧。

    Attributes:
        items: 对话摘要列表。
    """

    items: list[ConversationSummaryResponse]


class SealRequestCreate(BaseModel):
    """发起一次封存。

    Attributes:
        request_id: 客户端生成的幂等请求标识。
        target: 封存目标（window 封当前窗口，conversation 封整条对话）。
    """

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=64)
    # 封一个窗口（封存这一段），还是封整条对话（开新对话）。
    target: Literal["window", "conversation"] = "window"


class SealRequestResponse(BaseModel):
    """一次封存的进度。

    Attributes:
        request_id: 幂等请求标识。
        conversation_id: 发起封存的对话标识。
        window_id: 要封存的窗口标识。
        target: 封存目标级别。
        state: 当前封存状态（pending、done 或 cancelled）。
        through_turn_seq: 摘要需覆盖到的最后完整轮序号。
        result_window_id: 封存完成后新建的窗口标识。
        result_conversation_id: 对话级封存新建的对话标识；窗口级为 None。
        created_at: 发起封存的时间。
        finished_at: 封存完成或取消的时间。
    """

    request_id: str
    conversation_id: str
    window_id: str
    target: Literal["window", "conversation"]
    state: Literal["pending", "done", "cancelled"]
    through_turn_seq: int
    result_window_id: str | None
    result_conversation_id: str | None
    created_at: datetime
    finished_at: datetime | None


class SealStateResponse(BaseModel):
    """一条对话最近一次封存请求；没发起过时为 null。

    Attributes:
        seal: 最近一次封存请求进度；未发起过时为 None。
    """

    seal: SealRequestResponse | None


class CancelSealRequest(BaseModel):
    """取消一次还在等的封存。

    Attributes:
        request_id: 要取消的封存请求标识。
    """

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=64)


class CancelSealResponse(BaseModel):
    """取消封存的回执。

    Attributes:
        cancelled: 本次操作是否实际取消了封存请求。
        request_id: 被取消的封存请求标识；未取消时为 None。
    """

    cancelled: bool
    request_id: str | None
