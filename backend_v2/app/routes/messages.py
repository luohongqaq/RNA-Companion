"""处理消息提交、分页、重试和取消的 HTTP 请求。

路由将已校验的请求转成收消息命令，从保存回执选取响应字段并返回 202。
消息服务负责提交后通知，路由无需等待后台回复完成。历史页和取消回执按响应模型
读取业务对象的属性，客户端可原样回传下一页游标。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.dependencies import get_message_service, reply_dispatcher_enabled
from app.schemas.message import (
    AcceptMessageRequest,
    AcceptedMessageResponse,
    CancelReplyResponse,
    ReplyErrorResponse,
    ReplyStatusResponse,
    RetryReplyResponse,
    MessagePageResponse,
)
from features.conversation import MessageService
from contracts.conversation import MessageCommand, ReplyStatus


router = APIRouter(prefix="/api/v1/conversations", tags=["角色对话"])
Service = Annotated[MessageService, Depends(get_message_service)]
PAGE_LIMIT_DEFAULT = MessageService.DEFAULT_PAGE_SIZE
PAGE_LIMIT_MAX = MessageService.MAX_PAGE_SIZE


@router.post("/{conversation_id}/messages", status_code=202, response_model=AcceptedMessageResponse)
async def accept_message(
    conversation_id: str,
    payload: AcceptMessageRequest,
    service: Service,
) -> AcceptedMessageResponse:
    """收一条消息，提交后返回 202 回执。

    同一 `request_id` 重发且内容相同会原样返回上次的回执；内容不同返回 409。
    首条消息会建立该对话的第一个窗口和第一个回合。

    Args:
        conversation_id: 对话标识。
        payload: 消息正文、请求标识和可选的客户端时间与角色。
        service: 消息服务。

    Returns:
        回执：请求标识、消息、回合、输入版本、任务和两个状态。

    Raises:
        NotFoundError: 对话不存在。
        InvalidStateError: 请求带的角色与对话不符。
        IdempotencyConflictError: 同一请求标识提交了不同内容。
        TurnInputTooLarge: 本轮累计的用户输入超过单轮上限。
    """
    command = MessageCommand(**payload.model_dump())
    accepted = await service.accept_message(conversation_id, command)
    return AcceptedMessageResponse.model_validate(accepted, from_attributes=True)


@router.post("/{conversation_id}/retry", response_model=RetryReplyResponse)
async def retry_reply(conversation_id: str, service: Service, job_id: str | None = None) -> RetryReplyResponse:
    """重试失败的回复或重新生成已取消的回复。

    幂等：第一次返回被放回的任务，之后没有可重试的任务，`retried` 为 false。

    Args:
        conversation_id: 对话标识。
        service: 消息服务。
        job_id: 可选的目标任务，不匹配时不重试。

    Returns:
        重试回执，带上任务标识。

    Raises:
        NotFoundError: 对话不存在。
    """
    job_id = await service.retry_reply(conversation_id, job_id)
    return RetryReplyResponse(retried=job_id is not None, job_id=job_id)


@router.post("/{conversation_id}/cancel", response_model=CancelReplyResponse)
async def cancel_reply(conversation_id: str, service: Service, job_id: str | None = None) -> CancelReplyResponse:
    """取消当前回合还没落地的回复。

    只影响"正在等的那条"：已经完成的回复不会回滚。取消和事件写在同一笔事务里，
    所以前端刷新或重连都能从事件表里看到这次取消。

    没有可取消的任务不算错误：回复可能刚好完成，重复点击也很常见。这时
    `cancelled` 为 false、`event_id` 为空，前端按"已经结束"处理。

    Args:
        conversation_id: 对话标识。
        service: 消息服务。
        job_id: 可选的目标任务，不匹配时不取消。

    Returns:
        取消回执；`cancelled=false` 表示没有可取消的任务。

    Raises:
        NotFoundError: 对话不存在。
    """
    result = await service.cancel_reply(conversation_id, job_id)
    return CancelReplyResponse.model_validate(result, from_attributes=True)


@router.get("/{conversation_id}/reply", response_model=ReplyStatusResponse)
async def get_reply_status(
    conversation_id: str, service: Service, enabled: Annotated[bool, Depends(reply_dispatcher_enabled)],
) -> ReplyStatusResponse:
    """读取当前输入版本对应的回复状态，供页面首次加载和重连后恢复。"""
    view = await service.get_reply_status(conversation_id)
    return ReplyStatusResponse(
        turn_id=view.turn_id, input_version=view.input_version, job_id=view.job_id,
        state=view.state, can_cancel=view.can_cancel, can_retry=view.can_retry,
        dispatcher_enabled=enabled,
        error=ReplyErrorResponse() if view.state == ReplyStatus.FAILED else None,
    )


@router.get("/{conversation_id}/messages", response_model=MessagePageResponse)
async def list_messages(
    conversation_id: str,
    service: Service,
    window_id: Annotated[str | None, Query(min_length=1)] = None,
    cursor: Annotated[str | None, Query(min_length=1)] = None,
    limit: Annotated[int, Query(ge=1, le=PAGE_LIMIT_MAX)] = PAGE_LIMIT_DEFAULT,
) -> MessagePageResponse:
    """从新到旧取消息，按时间从旧到新返回一页。

    不传 `window_id` 读整条对话：跨过的窗口边界不会出现在结果里，
    主界面可以一直往上滚。传了只读那一段，同时带回相邻两段的标识便于上下翻。
    第一页不带 `cursor`；拿到 `next_cursor` 后原样回传就是更旧的一页。

    Args:
        conversation_id: 对话标识。
        service: 消息服务。
        window_id: 只读这一段窗口。
        cursor: 上一页返回的 `next_cursor`。
        limit: 本页最多几条。

    Returns:
        本页消息、相邻窗口标识和下一页游标。

    Raises:
        NotFoundError: 对话或窗口不存在。
        InvalidInputError: 游标格式不对。
    """
    page = await service.list_messages(conversation_id, window_id, cursor, limit)
    return MessagePageResponse.model_validate(page, from_attributes=True)
