"""按固定目录快照版本读取指定角色的一张独立事件卡详情。

先核对快照版本与独立可见性，再按锁定 revision 读取正文并校验归属与版本指纹，
通过 EventCard.to_public_content 排除被更正条目与内部证据。
"""

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import EventCardMemoryDetail

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotEventCardDetailReading:
    """在固定目录快照下读取单张独立事件卡的公开详情。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._reader = SnapshotReader(session)

    async def run(
        self, character_id: str, snapshot_version: int, card_id: str,
    ) -> EventCardMemoryDetail:
        """按快照版本读取并校验独立事件卡，返回强类型公开详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            card_id: 正式事件卡标识。

        Returns:
            已排除被更正条目与内部证据的独立事件卡公开详情。
        """
        snapshot, document_version = await self._reader.read_document_version(
            character_id, snapshot_version, SnapshotMemoryType.EVENT, card_id,
        )
        return self._reader.build_event_card_detail(snapshot, document_version)
