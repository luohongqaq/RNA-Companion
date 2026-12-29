"""在固定目录快照中按日期口径与关键词倒序检索独立事件卡。

仅扫描 linked_topic_id 为空的独立事件卡，已并入主题的卡片和未发布增量不可见。
按获知日筛选时直接下推日期范围到数据库索引；按发生日筛选时分批扫描历史正文
条目中的 occurrence_time，凑满本页上限加一条即停止扫描。
"""

from collections.abc import Sequence
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import EventCardMemoryDetail, DateFilterKind

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotEventCardSearching:
    """在指定目录快照中按日期范围、日期口径和关键词检索独立事件卡。"""

    MIN_SCAN_BATCH_SIZE = 20

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次检索使用的只读会话。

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
        literal_terms: Sequence[str] = (),
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        date_basis: DateFilterKind = DateFilterKind.ACQUIRE,
    ) -> tuple[tuple[EventCardMemoryDetail, ...], bool]:
        """按获知日倒序流式检索符合条件的独立事件卡。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            limit: 本页最多返回的事件卡数量。
            literal_terms: 可选已规范化的字面关键词序列，满足 OR 匹配。
            cursor: 上一页末条命中卡片的 `(acquire_date, card_id)`，首页为 None。
            start_date: 可选起始日期（含当天）。
            end_date: 可选结束日期（含当天）。
            date_basis: 日期筛选口径（获知日或发生日）。

        Returns:
            `(本页命中事件卡详情元组, 是否还有更多命中结果)`。
        """
        # 1. 先校验快照版本可用性；空目录版本 0 直接返回。
        await self._reader.ensure_readable(character_id, snapshot_version)
        if snapshot_version == 0:
            return (), False

        # 仅按获知日查询时可将日期范围直接下推到 memory_snapshots 索引；按发生日需检查条目正文。
        sql_start = start_date if date_basis is DateFilterKind.ACQUIRE else None
        sql_end = end_date if date_basis is DateFilterKind.ACQUIRE else None

        matched_details: list[EventCardMemoryDetail] = []
        scan_cursor = cursor
        batch_size = max(limit * 4, self.MIN_SCAN_BATCH_SIZE)

        # 2. 按获知日倒序分批读取快照锁定的独立事件卡，凑满 limit + 1 条即停。
        while True:
            rows, has_more_in_catalog = await self._reader.read_page(
                character_id,
                snapshot_version,
                SnapshotMemoryType.EVENT,
                batch_size,
                cursor=scan_cursor,
                start_date=sql_start,
                end_date=sql_end,
                verify_version=False,
            )
            if not rows:
                break

            for snapshot, document_version in rows:
                detail = self._reader.build_event_card_detail(snapshot, document_version)
                if not detail.document.matches_date_range(start_date, end_date, date_basis):
                    continue
                if literal_terms and not detail.document.contains_any_term(literal_terms):
                    continue
                matched_details.append(detail)
                if len(matched_details) > limit:
                    return tuple(matched_details[:limit]), True

            if not has_more_in_catalog:
                break

            last_snapshot, _ = rows[-1]
            assert last_snapshot.memory_date is not None
            scan_cursor = (last_snapshot.memory_date, last_snapshot.document_id)

        return tuple(matched_details), False
