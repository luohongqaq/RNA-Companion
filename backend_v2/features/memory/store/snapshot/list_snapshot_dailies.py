"""按归属日期倒序读取快照中的日记目录。

SnapshotReader 固定区间和正文版本，本脚本提取当时的标题和分页字段，
交给 MemorySnapshotService 生成下一页游标。
"""

from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import DailyMemoryListItem

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotDailyListing:
    """在指定目录快照中读取日记摘要。"""

    def __init__(self, session: AsyncSession) -> None:
        """使用仓储提供的读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._reader = SnapshotReader(session)

    async def run(
        self, character_id: str, snapshot_version: int, limit: int, *,
        cursor: tuple[date, str] | None = None, start_date: date | None = None, end_date: date | None = None,
    ) -> tuple[tuple[DailyMemoryListItem, ...], bool]:
        """读取一页日记目录。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录版本。
            limit: 单页数量上限。
            cursor: 上页最后的日期和文档标识。
            start_date: 最早归属日，含当天。
            end_date: 最晚归属日，含当天。

        Returns:
            日记摘要和是否还有下一页。
        """
        rows, has_more = await self._reader.read_page(
            character_id, snapshot_version, SnapshotMemoryType.DAILY, limit,
            cursor=cursor, start_date=start_date, end_date=end_date,
        )
        items = []
        for snapshot, document_version in rows:
            document = self._reader.parse_daily(document_version)
            assert snapshot.memory_date is not None
            items.append(DailyMemoryListItem(
                document_id=snapshot.document_id, memory_date=snapshot.memory_date,
                title=document.title, revision=snapshot.revision, updated_at=snapshot.updated_at,
            ))
        return tuple(items), has_more
