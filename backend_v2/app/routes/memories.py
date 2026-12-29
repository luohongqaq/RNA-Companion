"""提供日记、主题、独立事件和用户画像的只读 HTTP 接口。

路由只做参数提取与响应转换，角色隔离、游标校验、指纹核对与内部证据过滤均由
记忆查询和快照服务完成。即使关闭记忆生产，已发布的正式记忆仍可正常浏览。
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query

from app.dependencies import get_container, get_memory_query_service
from app.container import ApplicationContainer
from app.schemas.memory import (
    DailyMemoryDetailResponse, DailyMemoryPageResponse,
    JournalDetail, JournalItem, JournalPage,
    TopicMemoryDetailResponse, TopicMemoryPageResponse,
)
from contracts.memory import MemoryDocumentKind, SnapshotListRequest, UserProfileListRequest
from features.memory import MemoryQueryService


router = APIRouter(prefix="/api/v1/memories", tags=["长期记忆"])
QueryService = Annotated[MemoryQueryService, Depends(get_memory_query_service)]
PAGE_LIMIT_DEFAULT = MemoryQueryService.DEFAULT_PAGE_SIZE
PAGE_LIMIT_MAX = MemoryQueryService.MAX_PAGE_SIZE


@router.get("/daily", response_model=DailyMemoryPageResponse)
async def list_daily_memories(
    service: QueryService,
    character_id: Annotated[str, Query(min_length=1, max_length=128)],
    limit: Annotated[int, Query(ge=1, le=PAGE_LIMIT_MAX)] = PAGE_LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2048)] = None,
) -> DailyMemoryPageResponse:
    """按日记日期从晚到早分页列出角色的正式日记。

    Args:
        service: 正式记忆只读查询服务。
        character_id: 所属角色标识。
        limit: 本页最多返回的日记数，默认 20，最大 100。
        cursor: 上一页返回的游标。

    Returns:
        本页正式日记摘要和下一页游标。
    """
    page = await service.list_daily_memories(character_id, limit=limit, cursor=cursor)
    return DailyMemoryPageResponse.model_validate(page)


@router.get("/topic", response_model=TopicMemoryPageResponse)
async def list_topic_memories(
    service: QueryService,
    character_id: Annotated[str, Query(min_length=1, max_length=128)],
    limit: Annotated[int, Query(ge=1, le=PAGE_LIMIT_MAX)] = PAGE_LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2048)] = None,
) -> TopicMemoryPageResponse:
    """按更新时间从新到旧分页列出角色的正式主题。

    Args:
        service: 正式记忆只读查询服务。
        character_id: 所属角色标识。
        limit: 本页最多返回的主题数，默认 20，最大 100。
        cursor: 上一页返回的游标。

    Returns:
        本页正式主题摘要和下一页游标。
    """
    page = await service.list_topic_memories(character_id, limit=limit, cursor=cursor)
    return TopicMemoryPageResponse.model_validate(page)


@router.get("/daily/{document_id}", response_model=DailyMemoryDetailResponse)
async def get_daily_memory(
    document_id: str,
    service: QueryService,
    character_id: Annotated[str, Query(min_length=1, max_length=128)],
) -> DailyMemoryDetailResponse:
    """按文档标识读取指定角色下某篇正式日记的公开详情。

    Args:
        document_id: 正式日记文档标识。
        service: 正式记忆只读查询服务。
        character_id: 所属角色标识。

    Returns:
        不含内部来源回合与证据原话的正式日记详情。
    """
    detail = await service.get_daily_memory(character_id, document_id)
    return DailyMemoryDetailResponse.model_validate(detail)


@router.get("/topic/{document_id}", response_model=TopicMemoryDetailResponse)
async def get_topic_memory(
    document_id: str,
    service: QueryService,
    character_id: Annotated[str, Query(min_length=1, max_length=128)],
) -> TopicMemoryDetailResponse:
    """按文档标识读取指定角色下某个正式主题的公开详情。

    Args:
        document_id: 正式主题标识。
        service: 正式记忆只读查询服务。
        character_id: 所属角色标识。

    Returns:
        仅包含可见条目与可见分段的正式主题详情。
    """
    detail = await service.get_topic_memory(character_id, document_id)
    return TopicMemoryDetailResponse.model_validate(detail)


@router.get("/{kind}", response_model=JournalPage)
async def list_journal(
    kind: Literal["event", "profile"],
    container: Annotated[ApplicationContainer, Depends(get_container)],
    character_id: Annotated[str, Query(min_length=1, max_length=128)],
    limit: Annotated[int, Query(ge=1, le=100)] = PAGE_LIMIT_DEFAULT,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2048)] = None,
    snapshot_version: Annotated[int | None, Query(ge=0)] = None,
) -> JournalPage:
    """按固定目录版本浏览独立事件或有效画像。"""
    service = container.memory_snapshot_service
    if snapshot_version is None:
        snapshot_version = (await service.get_snapshot_version(character_id)).current_version
    if kind == "profile":
        page = await service.list_snapshot_user_profiles(
            UserProfileListRequest(character_id, snapshot_version, limit=limit, cursor=cursor)
        )
        items = [
            JournalItem(document_id=item.document_id, title=item.name, revision=item.revision,
                        updated_at=item.updated_at) for item in page.items
        ]
    else:
        page = await service.list_snapshot_event_cards(
            SnapshotListRequest(character_id, snapshot_version, limit=limit, cursor=cursor)
        )
        items = [JournalItem.model_validate(item) for item in page.items]
    return JournalPage(items=items, next_cursor=page.next_cursor, snapshot_version=snapshot_version)


@router.get("/{kind}/{document_id}", response_model=JournalDetail)
async def read_journal(
    kind: Literal["event", "profile"],
    document_id: str,
    container: Annotated[ApplicationContainer, Depends(get_container)],
    character_id: Annotated[str, Query(min_length=1, max_length=128)],
) -> JournalDetail:
    """打开最新正式正文，过滤内部证据、审核结论和草稿。"""
    service = container.memory_snapshot_service
    version = (await service.get_snapshot_version(character_id)).current_version
    if kind == "profile":
        detail = await service.get_snapshot_user_profile(character_id, version, document_id)
        return JournalDetail(document_id=detail.document_id, character_id=character_id,
                             title=detail.name, revision=detail.revision,
                             updated_at=detail.updated_at, document=detail.document)
    return JournalDetail.model_validate(await service.get_snapshot_event_card(character_id, version, document_id))


@router.get("/{kind}/{document_id}/revision", response_model=int)
async def get_memory_revision(
    kind: MemoryDocumentKind,
    document_id: str,
    service: QueryService,
    character_id: Annotated[str, Query(min_length=1, max_length=128)],
) -> int:
    """获取指定角色下某篇正式记忆的当前版本号，供详情页检查更新。

    Args:
        kind: 文档类型（daily 或 topic）。
        document_id: 正式文档标识。
        service: 正式记忆只读查询服务。
        character_id: 所属角色标识。

    Returns:
        当前正式版本号。
    """
    return await service.get_memory_revision(character_id, kind, document_id)
