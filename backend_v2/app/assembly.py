"""装配应用所需的资源。

应用启动时依次打开数据库和向量库，失败或关闭时按相反顺序释放。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from typing import TYPE_CHECKING

from infrastructure.data_directory import lock_data_directory
from infrastructure.llm.chat_client import configure_usage_store
from infrastructure.logging import persist_logs
from infrastructure.qdrant import open_qdrant
from infrastructure.sqlite import SQLiteDatabase, open_sqlite

from features.character import migrate as migrate_characters
from features.context_compaction import migrate as migrate_compaction
from features.conversation import migrate as migrate_conversations
from features.memory import migrate as migrate_memory
from features.recall import migrate as migrate_recall
from features.tts import migrate as migrate_tts

from .config import RuntimeSettings

if TYPE_CHECKING:
    from qdrant_client import AsyncQdrantClient


logger = logging.getLogger("rna_companion.lifecycle")


@asynccontextmanager
async def open_resources(settings: RuntimeSettings) -> AsyncIterator[tuple[SQLiteDatabase, AsyncQdrantClient]]:
    """按顺序启动基础资源，退出或启动失败时反向释放。
    """
    async with AsyncExitStack() as stack:
        # stack.enter_context() 同步：“立即执行 + 登记清理动作”。
        stack.enter_context(lock_data_directory(settings.data_dir))
        # 等待异步资源启动成功，再登记退出时的清理动作。
        await stack.enter_async_context(persist_logs(
            settings.log_database_path,
            level=settings.log_level,
            retention_days=settings.log_retention_days,
        ))
        configure_usage_store(settings.log_database_path)
        stack.callback(configure_usage_store, None)
        try:
            database = await stack.enter_async_context(open_sqlite(settings.database_path))
            # 建表在开放流量之前完成：路由不用处理"表还不存在"的情况。
            await migrate_characters(database)
            await migrate_conversations(database)
            await migrate_compaction(database)
            # 即使暂停记忆生产也照常建表，已有记忆仍可查询。
            await migrate_memory(database)
            await migrate_recall(database)
            await migrate_tts(database)
            qdrant = await stack.enter_async_context(open_qdrant(settings.qdrant_path))
        except Exception as exc:
            logger.error(
                "application_start_failed error_type=%s error=%s", type(exc).__name__, exc,
            )
            raise

        # 登记在资源都开好之后：启动失败时不该出现"已停止"的日志。
        stack.callback(logger.info, "application_stopped")
        logger.info("application_started")
        yield database, qdrant
