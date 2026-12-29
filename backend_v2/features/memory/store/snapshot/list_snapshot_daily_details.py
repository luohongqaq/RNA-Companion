"""按归属日期倒序分页读取固定目录快照中的完整正式日记正文。

与仅返回摘要的 SnapshotDailyListing 区分，本脚本面向在线召回的 list(kind="daily")
直接交付整篇公开日记详情；多取一条判断是否还有下一页，游标编解码由
MemorySnapshotService 负责。
"""

from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import DailyMemoryDetail

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotDailyDetailListing:
    """在指定目录快照中按归属日期倒序读取一页完整正式日记。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._reader = SnapshotReader(session)

    async def run(
        self,
        character_id: str,
        snapshot_version: int,
        limit: int,
        *,
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[tuple[DailyMemoryDetail, ...], bool]:
        """按日期倒序查询快照内一页完整日记详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            limit: 本页最多返回的日记篇数。
            cursor: 上一页末条的 `(memory_date, document_id)`，首页为 None。
            start_date: 可选最早归属日（含当天）。
            end_date: 可选最晚归属日（含当天）。

        Returns:
            `(本页完整日记详情元组, 是否还有下一页)`。
        """
        rows, has_more = await self._reader.read_page(
            character_id,
            snapshot_version,
            SnapshotMemoryType.DAILY,
            limit,
            cursor=cursor,
            start_date=start_date,
            end_date=end_date,
        )
        details = tuple(
            self._reader.build_daily_detail(snapshot, document_version)
            for snapshot, document_version in rows
        )
        return details, has_more
