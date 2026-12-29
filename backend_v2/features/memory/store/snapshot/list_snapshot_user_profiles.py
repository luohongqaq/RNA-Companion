"""按得知/更新时间倒序读取固定快照中的有效用户画像栏目目录。

对齐 `list_snapshot_event_cards.py` 的快照查询风格：固定快照仅返回当前有效
（`active`）的最新用户画像，支持按 7 大固定栏目筛选并流式分页，供在线召回
`ProfileAgent` 按栏目读取。
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import UserProfileCategory, UserProfileListItem

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotUserProfileListing:
    """在指定目录快照中按栏目分页读取有效用户画像目录摘要。"""

    def __init__(self, session: AsyncSession) -> None:
        """使用仓储提供的只读会话。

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
        cursor: tuple[datetime, str] | None = None,
        category: UserProfileCategory | None = None,
    ) -> tuple[tuple[UserProfileListItem, ...], bool]:
        """按快照排序时间倒序流式读取符合栏目条件的一页有效用户画像。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            limit: 单页数量上限。
            cursor: 上页末条记录的 `(updated_at, fact_id)`，首页为 None。
            category: 可选限定 7 大栏目之一；None 表示全部栏目。

        Returns:
            `(本页有效用户画像目录项元组, 是否还有下一页)`。
        """
        await self._reader.ensure_readable(character_id, snapshot_version)
        if snapshot_version == 0:
            return (), False

        # 数据库先筛选栏目，再取一页。仅为本页记录还原和校验正文。
        rows, has_more = await self._reader.read_page(
            character_id, snapshot_version, SnapshotMemoryType.PROFILE, limit,
            cursor=cursor, verify_version=False, profile_category=category,
        )
        items = tuple(
            self._reader.build_user_profile_list_item(snapshot, version)
            for snapshot, version in rows
        )
        return items, has_more
