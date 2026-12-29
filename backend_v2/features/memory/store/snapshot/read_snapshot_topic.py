"""按固定目录快照版本读取指定角色的一个正式主题详情。

先核对快照版本与区间可见性，再按锁定 revision 读取正文并校验归属与版本指纹，
通过 TopicDocument.to_public_content 仅保留有效可见条目与可见分段。
"""

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import TopicMemoryDetail

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotTopicDetailReading:
    """在固定目录快照下读取单个正式主题的公开详情。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._reader = SnapshotReader(session)

    async def run(
        self, character_id: str, snapshot_version: int, topic_id: str,
    ) -> TopicMemoryDetail:
        """按快照版本读取并校验正式主题，返回强类型公开详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            topic_id: 正式主题标识。

        Returns:
            仅含有效可见条目与可见分段的主题公开详情。
        """
        snapshot, document_version = await self._reader.read_document_version(
            character_id, snapshot_version, SnapshotMemoryType.TOPIC, topic_id,
        )
        return self._reader.build_topic_detail(snapshot, document_version)
