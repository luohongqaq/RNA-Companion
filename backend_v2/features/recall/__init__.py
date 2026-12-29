"""组织回复前的长期记忆召回。

公开数据由 `contracts.recall` 提供。应用启动时通过 `migrate()` 建表，
通过 `build_recall_progress_service()` 装配单回合进度、步骤轨迹、跨回合工具缓存
与快照引用保护服务，通过 `build_recall_runtime()` 装配完整的在线记忆召回编排服务
`RecallService`；语义命中正文预览由 `RecallMaterialReader` 负责读取。
"""

from infrastructure.sqlite import SQLiteDatabase

from .config import RecallConfig
from .branches.memory.material_reader import RecallMaterialReader
from .recall_progress_service import RecallProgressService
from .recall_service import RecallService
from .recall_store_sqlite import SQLiteRecallStore
from .runtime import build_recall_runtime
from .script.module_db_schema import RECALL_SCHEMA, migrate

__all__ = [
    "RECALL_SCHEMA",
    "RecallConfig",
    "RecallMaterialReader",
    "RecallProgressService",
    "RecallService",
    "build_recall_progress_service",
    "build_recall_runtime",
    "migrate",
]


def build_recall_progress_service(
    database: SQLiteDatabase,
    config: RecallConfig | None = None,
) -> RecallProgressService:
    """装配不依赖模型网关的召回进度、跨回合工具缓存与快照引用保护服务。

    Args:
        database: 已完成表迁移的业务库。
        config: 搜索思考时间与孤儿宽限期配置，省略时采用默认值。

    Returns:
        可用于进度持久化、恢复、工具缓存读写与快照引用查询的服务。
    """
    return RecallProgressService(SQLiteRecallStore(database), config=config)
