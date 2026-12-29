"""提供对话窗口分页、标题修改及封存窗口记忆状态与重试接口。

路由将路径中的对话标识传给服务，用响应模型筛选窗口字段。
标题规范化和窗口归属检查由对话模块执行，所属对话标识不重复写入响应。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.dependencies import get_conversation_service, get_memory_production_service
from app.schemas.window import RetryWindowMemoryResponse, WindowMemoryResponse
from features.memory import MemoryProductionService
from app.schemas.window import RenameWindowRequest, WindowPageResponse, WindowResponse
from features.conversation import ConversationService


# 窗口挂在对话下面：路径里的 conversation_id 既是所属关系，也是访问边界。
router = APIRouter(prefix="/api/v1/conversations", tags=["角色对话"])
Service = Annotated[ConversationService, Depends(get_conversation_service)]
Production = Annotated[MemoryProductionService, Depends(get_memory_production_service)]
PAGE_LIMIT_DEFAULT = ConversationService.DEFAULT_PAGE_SIZE
PAGE_LIMIT_MAX = ConversationService.MAX_PAGE_SIZE


@router.get("/{conversation_id}/windows", response_model=WindowPageResponse)
async def list_windows(
    conversation_id: str,
    service: Service,
    cursor: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=PAGE_LIMIT_MAX)] = PAGE_LIMIT_DEFAULT,
) -> WindowPageResponse:
    """按序号从新到旧列出对话里的窗口。

    第一页不带 `cursor`；拿到 `next_cursor` 后原样回传就是下一页。
    `next_cursor` 为 null 表示到头了。进行中的窗口状态是 `current`，排在第一条。

    Args:
        conversation_id: 对话标识。
        service: 对话服务。
        cursor: 上一页返回的 `next_cursor`。
        limit: 本页最多几条。

    Returns:
        本页窗口和下一页游标。

    Raises:
        NotFoundError: 对话不存在。
    """
    page = await service.list_windows(conversation_id, cursor, limit)
    return WindowPageResponse.model_validate(page, from_attributes=True)


@router.patch("/{conversation_id}/windows/{window_id}", response_model=WindowResponse)
async def rename_window(
    conversation_id: str,
    window_id: str,
    payload: RenameWindowRequest,
    service: Service,
) -> WindowResponse:
    """给一个窗口起名字，或清掉名字。

    名字只是标签：可以重名、不影响排序、封存之后也能改。
    提交 `{"title": null}` 或空字符串表示恢复按时间区间显示。

    Args:
        conversation_id: 对话标识。
        window_id: 窗口标识。
        payload: 新名字。
        service: 对话服务。

    Returns:
        改完之后的窗口。

    Raises:
        NotFoundError: 窗口不存在，或它不属于这条对话。
        InvalidInputError: 名字超过长度上限。
    """
    window = await service.rename_window(conversation_id, window_id, payload.title)
    return WindowResponse.model_validate(window, from_attributes=True)


@router.get("/{conversation_id}/windows/{window_id}/memory")
async def read_window_memory(
    conversation_id: str, window_id: str, service: Service, production: Production,
) -> WindowMemoryResponse:
    """查询当前对话中一个封存窗口的记忆生成状态。"""
    await service.require_sealed_window(conversation_id, window_id)
    return WindowMemoryResponse(state=await production.read_window_status(window_id))


@router.post("/{conversation_id}/windows/{window_id}/memory/retry")
async def retry_window_memory(
    conversation_id: str, window_id: str, service: Service, production: Production,
) -> RetryWindowMemoryResponse:
    """重试封存窗口下仍需人工干预的任务，重复点击不会重复入队。"""
    await service.require_sealed_window(conversation_id, window_id)
    return RetryWindowMemoryResponse(reopened=await production.retry_failed_window(window_id))
