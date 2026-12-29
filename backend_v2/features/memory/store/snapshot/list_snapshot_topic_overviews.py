"""按日期范围和日期口径盘点固定目录快照中有进展的正式主题概览。

为在线召回的 list(kind="topic") 提供稳定的时段盘点能力：基于每个主题在当前快照
锁定的历史正文版本，筛选落在指定日期范围和口径内的日块，按范围内最新进展日倒序、
同日按 topic_id 倒序分页返回。
"""

from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import DateFilterKind, TopicOverview

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotTopicOverviewListing:
    """在固定目录快照下按时段进展盘点正式主题概览。"""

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
        date_basis: DateFilterKind = DateFilterKind.ACQUIRE,
    ) -> tuple[tuple[TopicOverview, ...], bool]:
        """按范围内最新进展日期倒序分页列出有进展的主题概览。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            limit: 本页最多返回的主题概览数。
            cursor: 上一页末条 `(latest_progress_date, topic_id)`，首页为 None。
            start_date: 可选起始日期（含当天）。
            end_date: 可选结束日期（含当天）。
            date_basis: 日期筛选口径（获知日或发生日）。

        Returns:
            `(本页主题概览元组, 是否还有下一页)`。
        """
        rows = await self._reader.read_all_visible(
            character_id, snapshot_version, SnapshotMemoryType.TOPIC,
        )
        overviews: list[TopicOverview] = []
        for snapshot, document_version in rows:
            detail = self._reader.build_topic_detail(snapshot, document_version)
            overview = detail.document.build_overview(
                document_id=detail.document_id,
                revision=detail.revision,
                updated_at=detail.updated_at,
                start_date=start_date,
                end_date=end_date,
                date_basis=date_basis,
            )
            if overview is not None:
                overviews.append(overview)

        # 按范围内最新进展日期倒序、同日按主题标识倒序，保证同名或同日主题次序稳定。
        overviews.sort(key=lambda item: (item.latest_progress_date, item.document_id), reverse=True)
        if cursor is not None:
            overviews = [
                item for item in overviews
                if (item.latest_progress_date, item.document_id) < cursor
            ]
        has_more = len(overviews) > limit
        return tuple(overviews[:limit]), has_more
