"""按快照内的更新时间倒序读取正式主题目录。

SnapshotReader 固定区间和正文版本，本脚本取该版本的名称和排序字段，
交给 MemorySnapshotService 生成下一页游标。
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import TopicMemoryListItem

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotTopicListing:
    """在指定目录快照中读取主题摘要。"""

    def __init__(self, session: AsyncSession) -> None:
        """使用仓储提供的读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._reader = SnapshotReader(session)

    async def run(
        self, character_id: str, snapshot_version: int, limit: int, *,
        cursor: tuple[datetime, str] | None = None,
    ) -> tuple[tuple[TopicMemoryListItem, ...], bool]:
        """读取一页主题目录。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录版本。
            limit: 单页数量上限。
            cursor: 上页最后的更新时间和主题标识。

        Returns:
            主题摘要和是否还有下一页。
        """
        rows, has_more = await self._reader.read_page(
            character_id, snapshot_version, SnapshotMemoryType.TOPIC, limit, cursor=cursor,
        )
        items = []
        for snapshot, document_version in rows:
            document = self._reader.parse_topic(snapshot, document_version)
            items.append(TopicMemoryListItem(
                document_id=snapshot.document_id, title=document.name,
                revision=snapshot.revision, updated_at=snapshot.updated_at,
            ))
        return tuple(items), has_more
