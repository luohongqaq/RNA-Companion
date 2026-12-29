"""按固定目录快照版本读取指定角色的单条用户画像详情。

与 `read_snapshot_event_card.py` 完全同构：先核对快照版本与角色归属，再按锁定
`revision` 读取 `memory_document_versions(kind='profile')` 并校验内容指纹。
"""

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import UserProfileDetail

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotUserProfileDetailReading:
    """在固定目录快照下读取单条用户画像的公开详情。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._reader = SnapshotReader(session)

    async def run(
        self, character_id: str, snapshot_version: int, fact_id: str,
    ) -> UserProfileDetail:
        """按快照版本读取并校验单条用户画像，返回强类型公开详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            fact_id: 用户画像文档标识。

        Returns:
            通过指纹校验的用户画像公开详情。
        """
        snapshot, document_version = await self._reader.read_document_version(
            character_id, snapshot_version, SnapshotMemoryType.PROFILE, fact_id,
        )
        return self._reader.build_user_profile_detail(snapshot, document_version)
