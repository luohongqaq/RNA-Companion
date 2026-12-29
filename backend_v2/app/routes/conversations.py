"""角色对话的入口。

路由解析对话操作和封存目标，调用对话服务及交接服务，再按 HTTP 模型组织响应。
封存条件和窗口交接由对话模块判断。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from app.dependencies import get_conversation_service, get_handoff_service
from app.schemas.conversation import (
    CancelSealRequest,
    CancelSealResponse,
    ConversationListResponse,
    ConversationResponse,
    ConversationSummaryResponse,
    OpenConversationRequest,
    SealRequestCreate,
    SealRequestResponse,
    SealStateResponse,
)
from features.conversation import ConversationService, HandoffService
from contracts.conversation import SealState, SealTarget


router = APIRouter(prefix="/api/v1/conversations", tags=["角色对话"])
Service = Annotated[ConversationService, Depends(get_conversation_service)]
Handoff = Annotated[HandoffService, Depends(get_handoff_service)]


@router.post("", response_model=ConversationResponse)
async def open_conversation(
    payload: OpenConversationRequest,
    response: Response,
    service: Service,
) -> ConversationResponse:
    """按角色取得它在用的那条对话，没有就创建。

    同一个角色重复调用返回同一条：新建返回 201，复用返回 200。
    已经归档的对话不在其中——开新对话之后，这里返回的是新的那条。

    Args:
        payload: 角色标识。
        response: 用于写入新建时的状态码。
        service: 对话服务。

    Returns:
        对话的读视图。
    """
    result = await service.open_conversation(payload.character_id)
    if result.created:
        response.status_code = 201
    return ConversationResponse.model_validate(result.conversation, from_attributes=True)


@router.get("", response_model=ConversationListResponse)
async def list_conversations(
    character_id: Annotated[str, Query(min_length=1, max_length=64)],
    service: Service,
) -> ConversationListResponse:
    """列出角色的全部对话，从新到旧。

    在用的那条排在最前；每项带上当前窗口和最近一条消息的时间，列表不用再逐条查。

    Args:
        character_id: 角色标识。
        service: 对话服务。

    Returns:
        对话列表；这个角色还没有对话时为空。
    """
    items = await service.list_conversations(character_id)
    return ConversationListResponse.model_validate({"items": items}, from_attributes=True)


@router.get("/{conversation_id}", response_model=ConversationSummaryResponse)
async def read_conversation_summary(
    conversation_id: str,
    service: Service,
) -> ConversationSummaryResponse:
    """读一条对话的概览：在不在用、当前窗口在哪、最近一次说话在什么时候。

    已归档的对话同样能读，用于从历史里打开。

    Args:
        conversation_id: 对话标识。
        service: 对话服务。

    Returns:
        对话列表项。

    Raises:
        NotFoundError: 对话不存在。
    """
    summary = await service.read_conversation_summary(conversation_id)
    return ConversationSummaryResponse.model_validate(summary, from_attributes=True)


@router.post("/{conversation_id}/seal", response_model=SealRequestResponse, status_code=202)
async def request_seal(
    conversation_id: str,
    payload: SealRequestCreate,
    response: Response,
    handoff: Handoff,
) -> SealRequestResponse:
    """手动封存：`window` 封存这一段，`conversation` 开一条新对话。

    两种目标都要先有一份覆盖整窗的摘要。摘要还没写好时返回 202 和 `state: pending`，
    这期间这个对话不收新消息；已经覆盖整窗时直接封好，返回 200 和 `state: done`。
    同一个 `request_id` 重复提交返回同一次封存。

    Args:
        conversation_id: 对话标识。
        payload: 幂等标识和封存目标。
        response: 用于把"当场封好"改回 200。
        handoff: 交接服务。

    Returns:
        这次封存的进度。

    Raises:
        NotFoundError: 对话不存在。
        ConversationSealed: 这条对话已经归档。
        NothingToSeal: 窗口里还没有完整的一轮。
        TurnInProgress: 这一轮还在生成。
        SealInProgress: 这个窗口已经有一次封存在等。
    """
    seal = await handoff.request_seal(conversation_id, payload.request_id, SealTarget(payload.target))
    if seal.state is SealState.DONE:
        response.status_code = 200
    return SealRequestResponse.model_validate(seal, from_attributes=True)


@router.get("/{conversation_id}/seal", response_model=SealStateResponse)
async def read_seal(conversation_id: str, handoff: Handoff) -> SealStateResponse:
    """读这条对话最近一次封存请求。

    Args:
        conversation_id: 对话标识。
        handoff: 交接服务。

    Returns:
        最近一次封存；一次都没发起过时 `seal` 为 null。
    """
    seal = await handoff.read_seal(conversation_id)
    return SealStateResponse.model_validate({"seal": seal}, from_attributes=True)


@router.post("/{conversation_id}/seal/cancel", response_model=CancelSealResponse)
async def cancel_seal(
    conversation_id: str,
    payload: CancelSealRequest,
    handoff: Handoff,
) -> CancelSealResponse:
    """取消一次还在等的封存，窗口和消息保持原样。

    幂等：重复取消、或者摘要在点击之前刚好写好，都返回 `cancelled: false`。

    Args:
        conversation_id: 对话标识。
        payload: 封存请求标识。
        handoff: 交接服务。

    Returns:
        是否取消了。
    """
    result = await handoff.cancel_seal(conversation_id, payload.request_id)
    return CancelSealResponse.model_validate(result, from_attributes=True)