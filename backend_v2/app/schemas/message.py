"""定义消息和回复操作的 HTTP 请求与响应。

消息路由只公开操作所需的任务标识与状态，失败提示不包含内部模型异常。
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from contracts.conversation import ReplyStatus


class ReplyErrorResponse(BaseModel):
    """可安全展示给用户的失败信息。"""

    code: str = "reply_failed"
    detail: str = "回复生成失败，请重试。"


class ReplyStatusResponse(BaseModel):
    """当前回复快照和本次启动是否启用了回复派发器。"""

    turn_id: str | None
    input_version: int | None
    job_id: str | None
    state: ReplyStatus
    can_cancel: bool
    can_retry: bool
    dispatcher_enabled: bool
    error: ReplyErrorResponse | None


class AcceptMessageRequest(BaseModel):
    """一次收消息请求。

    Attributes:
        request_id: 客户端生成的幂等请求标识。
        content: 用户发送的消息正文。
        client_created_at: 客户端上报的带时区发送时间。
        character_id: 可选角色标识；缺省时沿用对话所属角色。
    """

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=128)
    # 单条消息的上限：再长也不该由模型读，前端会先拆。
    content: str = Field(min_length=1, max_length=10000)
    client_created_at: datetime | None = None
    character_id: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("client_created_at")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        """要求客户端时间带时区。

        库里存的是带时区的 UTC，猜测客户端时区会静默写错时间，所以这里直接拒。

        Args:
            value: 请求里带的客户端时间。

        Returns:
            原值。

        Raises:
            ValueError: 没有时区。
        """
        if value is not None and value.tzinfo is None:
            raise ValueError("client_created_at 必须带时区。")
        return value


class AcceptedMessageResponse(BaseModel):
    """202 回执：固定七个字段。

    Attributes:
        request_id: 客户端幂等请求标识。
        message_id: 落库后的用户消息标识。
        turn_id: 所属回合标识。
        input_version: 该回合当前的输入版本号。
        job_id: 创建或复用的回复任务标识。
        save_state: 消息持久化状态。
        generation_state: 回复生成任务状态。
    """

    request_id: str
    message_id: str
    turn_id: str
    input_version: int
    job_id: str
    save_state: str
    generation_state: str


class MessageResponse(BaseModel):
    """一条消息的读视图。

    Attributes:
        message_id: 消息唯一标识。
        turn_id: 所属回合标识。
        role: 消息角色（user 或 assistant）。
        content: 消息正文。
        created_at: 服务端记录的创建时间。
        client_created_at: 客户端上报的发送时间。
        pose_name: 角色回复选用的姿势名称。
        expression_name: 角色回复选用的表情名称。
    """

    message_id: str
    turn_id: str
    role: str
    content: str
    created_at: datetime
    client_created_at: datetime | None
    # 只有角色回复带视觉；用户消息和旧数据是 null。
    pose_name: str | None = None
    expression_name: str | None = None


class RetryReplyResponse(BaseModel):
    """手动重试的回执。

    Attributes:
        retried: 本次是否实际重新发起回复生成。
        job_id: 新建或重开的回复任务标识；未重试时为 None。
    """

    retried: bool
    job_id: str | None


class CancelReplyResponse(BaseModel):
    """取消回复的回执。

    Attributes:
        cancelled: 本次操作是否实际取消了回复任务。
        event_id: 写入的取消事件标识；未取消时为 None。
    """

    cancelled: bool
    event_id: int | None


class MessagePageResponse(BaseModel):
    """一页消息，按时间从旧到新。

    Attributes:
        window_id: 指定窗口查询时的窗口标识；连续读整条对话时为 None。
        older_window_id: 更旧的相邻窗口标识。
        newer_window_id: 更新的相邻窗口标识。
        items: 当前页消息列表。
        next_cursor: 前翻下一页使用的游标；已到头时为 None。
    """

    window_id: str | None
    older_window_id: str | None
    newer_window_id: str | None
    items: list[MessageResponse]
    next_cursor: str | None
