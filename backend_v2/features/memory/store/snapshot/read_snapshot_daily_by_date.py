"""按确切归属日期读取固定目录快照中的单篇正式日记。

供在线召回按日期直读日记和选中事件或主题日块后自动附带当天日记使用。
当天没有日记时返回 None；快照版本不可用或历史正文缺失时由 SnapshotReader 抛错。
"""

from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import DailyMemoryDetail

from .snapshot_reader import SnapshotReader


class SnapshotDailyByDateReading:
    """在指定目录快照中按归属日期读取单篇正式日记详情。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._reader = SnapshotReader(session)

    async def run(
        self, character_id: str, snapshot_version: int, memory_date: date,
    ) -> DailyMemoryDetail | None:
        """按日期读取快照内的正式日记详情，当天无日记返回 None。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            memory_date: 目标日记归属日期。

        Returns:
            通过指纹校验的日记公开详情；当天无日记时返回 None。
        """
        row = await self._reader.read_daily_by_date(character_id, snapshot_version, memory_date)
        if row is None:
            return None
        snapshot, document_version = row
        return self._reader.build_daily_detail(snapshot, document_version)
