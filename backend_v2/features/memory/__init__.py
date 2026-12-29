"""公开记忆生产、正式内容查询、快照读取和索引重建的服务与装配入口。

应用启动时通过 build_memory_query_service 装配 MemoryQueryService，关闭生成也能读正式内容。
在线召回通过 build_memory_snapshot_service 读取固定目录，未接入引用查询时禁止清理。
启用生产后，build_memory_runtime 返回 MemoryProductionService 和 MemoryRuntime。
需要维护向量库时由运行时调用 MemoryIndexRebuildService，仓储和各阶段处理器留在模块内。
"""

from infrastructure.sqlite import SchemaMigrator, SQLiteDatabase

from .config import MemoryConfig
from .memory_index_rebuild_service import MemoryIndexRebuildService
from .memory_semantic_search_service import MemorySemanticSearchService
from .memory_production_service import MemoryProductionService
from .memory_retention_service import (
    ListRecentlyUsedEventCardIds,
    ListUserActiveDays,
    MemoryRetentionService,
)
from .memory_store_sqlite import SQLiteMemoryStore
from .memory_query_service import MemoryQueryService
from .memory_snapshot_service import MemorySnapshotService, ReadEarliestPinnedVersion
from .runtime import MemoryRuntime, build_memory_runtime
from .script.module_db_schema import MEMORY_SCHEMA

__all__ = [
    "MEMORY_SCHEMA",
    "MemoryConfig",
    "MemoryIndexRebuildService",
    "MemorySemanticSearchService",
    "MemoryQueryService",
    "MemoryRetentionService",
    "MemorySnapshotService",
    "MemoryRuntime",
    "MemoryProductionService",
    "build_memory_query_service",
    "build_memory_retention_service",
    "build_memory_snapshot_service",
    "build_memory_runtime",
    "migrate",
]


def build_memory_query_service(database: SQLiteDatabase) -> MemoryQueryService:
    """装配不依赖模型网关的正式记忆只读查询服务。

    Args:
        database: 已打开的业务库。

    Returns:
        可用于分页列出、查看详情和读取版本号的查询服务。
    """
    return MemoryQueryService(SQLiteMemoryStore(database))


def build_memory_retention_service(
    database: SQLiteDatabase,
    *,
    list_user_active_days: ListUserActiveDays,
    list_recently_used_event_card_ids: ListRecentlyUsedEventCardIds | None = None,
) -> MemoryRetentionService:
    """装配独立事件卡按临界活跃日冷却的留存服务。

    Args:
        database: 已打开的业务库。
        list_user_active_days: 按单角色查询用户发言当地日期的只读回调。
        list_recently_used_event_card_ids: 按单角色查询近期召回已用事件卡集合的只读回调。

    Returns:
        可用于启动与低频维护轮询的留存服务。
    """
    return MemoryRetentionService(
        SQLiteMemoryStore(database),
        list_user_active_days=list_user_active_days,
        list_recently_used_event_card_ids=list_recently_used_event_card_ids,
    )


def build_memory_snapshot_service(
    database: SQLiteDatabase, *, read_earliest_pinned_version: ReadEarliestPinnedVersion | None = None,
) -> MemorySnapshotService:
    """为在线召回装配独立于后台生产的快照服务。

    Args:
        database: 已打开的业务库。
        read_earliest_pinned_version: 查询仍被召回依赖的最早版本，省略时只读。

    Returns:
        可按固定版本浏览和展开正文的快照服务。
    """
    return MemorySnapshotService(
        SQLiteMemoryStore(database), read_earliest_pinned_version=read_earliest_pinned_version,
    )


async def migrate(database: SQLiteDatabase) -> None:
    """升级记忆模块拥有的表。

    Args:
        database: 已打开的业务库。
    """
    await SchemaMigrator(database).apply((MEMORY_SCHEMA,))
