"""按固定目录快照版本读取指定角色的一篇正式日记详情。

先核对快照版本与区间可见性，再按锁定 revision 读取正文并核对版本自身指纹，
通过 DailyDocument.to_public_content 剔除内部来源与证据原话。
"""

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import DailyMemoryDetail

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotDailyDetailReading:
    """在固定目录快照下读取单篇正式日记的公开详情。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._reader = SnapshotReader(session)

    async def run(
        self, character_id: str, snapshot_version: int, document_id: str,
    ) -> DailyMemoryDetail:
        """按快照版本读取并校验正式日记，返回强类型公开详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            document_id: 正式日记文档标识。

        Returns:
            不含内部来源与证据原话的日记公开详情。
        """
        snapshot, document_version = await self._reader.read_document_version(
            character_id, snapshot_version, SnapshotMemoryType.DAILY, document_id,
        )
        return self._reader.build_daily_detail(snapshot, document_version)
