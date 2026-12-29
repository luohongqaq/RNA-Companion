"""按获知日倒序读取快照中可独立展示的事件卡。

SnapshotReader 排除已关联主题的映射，本脚本提取事件名称和分页字段，
交给 MemorySnapshotService 生成下一页游标。
"""

from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import EventCardMemoryListItem

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotEventCardListing:
    """在指定目录快照中读取独立事件卡摘要。"""

    def __init__(self, session: AsyncSession) -> None:
        """使用仓储提供的读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._reader = SnapshotReader(session)

    async def run(
        self, character_id: str, snapshot_version: int, limit: int, *,
        cursor: tuple[date, str] | None = None, start_date: date | None = None, end_date: date | None = None,
    ) -> tuple[tuple[EventCardMemoryListItem, ...], bool]:
        """读取一页独立事件卡目录。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录版本。
            limit: 单页数量上限。
            cursor: 上页最后的获知日和事件卡标识。
            start_date: 最早获知日，含当天。
            end_date: 最晚获知日，含当天。

        Returns:
            事件卡摘要和是否还有下一页。
        """
        rows, has_more = await self._reader.read_page(
            character_id, snapshot_version, SnapshotMemoryType.EVENT, limit,
            cursor=cursor, start_date=start_date, end_date=end_date,
        )
        items = []
        for snapshot, document_version in rows:
            card = self._reader.parse_event_card(snapshot, document_version)
            assert snapshot.memory_date is not None
            items.append(EventCardMemoryListItem(
                document_id=snapshot.document_id, acquire_date=snapshot.memory_date,
                title=card.name, revision=snapshot.revision, updated_at=snapshot.updated_at,
            ))
        return tuple(items), has_more
