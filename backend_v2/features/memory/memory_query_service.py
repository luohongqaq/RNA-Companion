"""为客户端提供最新正式日记和主题的只读查询。

服务校验查询参数并处理分页，仓储负责按角色读取正式内容。关闭后台生产后
仍可浏览。召回过程中需要固定历史目录版本的查询由 MemorySnapshotService 处理。
"""

from contracts.memory import (
    DailyMemoryDetail, DailyMemoryPage, MemoryDocumentKind, TopicMemoryDetail, TopicMemoryPage,
)

from .domain import pagination
from .domain.pagination import MemoryCursor, check_page_limit, require_id
from .memory_store import MemoryStore


class MemoryQueryService:
    """按角色提供正式记忆的分页、详情和当前正文版本号。"""

    DEFAULT_PAGE_SIZE = pagination.DEFAULT_PAGE_SIZE
    MAX_PAGE_SIZE = pagination.MAX_PAGE_SIZE

    def __init__(self, store: MemoryStore) -> None:
        """绑定正式记忆查询使用的仓储。"""
        self._store = store

    async def list_daily_memories(
        self, character_id: str, *, limit: int = DEFAULT_PAGE_SIZE, cursor: str | None = None,
    ) -> DailyMemoryPage:
        """按归属日期从晚到早列出正式日记。

        Args:
            character_id: 所属角色标识。
            limit: 单页数量，范围 1–100。
            cursor: 上一页返回的游标，首页省略。

        Returns:
            日记摘要和下一页游标。
        """
        character_id = require_id(character_id, "角色标识")
        check_page_limit(limit)
        pagination_cursor = MemoryCursor(MemoryDocumentKind.DAILY)
        items, has_more = await self._store.list_daily_memories(
            character_id, limit, cursor=pagination_cursor.decode_date(cursor),
        )
        next_cursor = pagination_cursor.encode(items[-1].memory_date, items[-1].document_id) if has_more else None
        return DailyMemoryPage(items=items, next_cursor=next_cursor)

    async def list_topic_memories(
        self, character_id: str, *, limit: int = DEFAULT_PAGE_SIZE, cursor: str | None = None,
    ) -> TopicMemoryPage:
        """按更新时间从新到旧列出正式主题。

        Args:
            character_id: 所属角色标识。
            limit: 单页数量，范围 1–100。
            cursor: 上一页返回的游标，首页省略。

        Returns:
            主题摘要和下一页游标。
        """
        character_id = require_id(character_id, "角色标识")
        check_page_limit(limit)
        pagination_cursor = MemoryCursor(MemoryDocumentKind.TOPIC)
        items, has_more = await self._store.list_topic_memories(
            character_id, limit, cursor=pagination_cursor.decode_topic(cursor),
        )
        next_cursor = pagination_cursor.encode(items[-1].updated_at, items[-1].document_id) if has_more else None
        return TopicMemoryPage(items=items, next_cursor=next_cursor)

    async def get_daily_memory(self, character_id: str, document_id: str) -> DailyMemoryDetail:
        """读取指定角色下某篇正式日记的公开详情。

        Args:
            character_id: 所属角色标识。
            document_id: 正式日记文档标识。

        Returns:
            已通过指纹校验并过滤内部证据的日记详情。

        Raises:
            InvalidInputError: 角色标识或文档标识为空。
            NotFoundError: 日记不存在或不属于该角色。
        """
        return await self._store.read_daily_memory_detail(
            require_id(character_id, "角色标识"), require_id(document_id, "文档标识"),
        )

    async def get_topic_memory(self, character_id: str, document_id: str) -> TopicMemoryDetail:
        """读取指定角色下某个正式主题的公开详情。

        Args:
            character_id: 所属角色标识。
            document_id: 正式主题标识。

        Returns:
            已通过指纹校验并过滤内部证据的主题详情。

        Raises:
            InvalidInputError: 角色标识或文档标识为空。
            NotFoundError: 主题不存在或不属于该角色。
        """
        return await self._store.read_topic_memory_detail(
            require_id(character_id, "角色标识"), require_id(document_id, "文档标识"),
        )

    async def get_memory_revision(
        self, character_id: str, kind: MemoryDocumentKind, document_id: str,
    ) -> int:
        """获取指定角色下某篇正式记忆的当前版本号。

        Args:
            character_id: 所属角色标识。
            kind: 文档类型（daily 或 topic）。
            document_id: 正式文档标识。

        Returns:
            当前正式版本号。

        Raises:
            InvalidInputError: 角色标识或文档标识为空。
            NotFoundError: 文档不存在或不属于该角色。
        """
        return await self._store.read_memory_revision(
            require_id(character_id, "角色标识"), kind, require_id(document_id, "文档标识"),
        )
