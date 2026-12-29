"""在固定目录快照中按日期口径和字面关键词倒序检索主题日块。

读取快照锁定的正式主题正文并按阶段展开日块，在主题名、阶段标题与日块公开条目中
做大小写不敏感 OR 匹配，按获知日期倒序、同日按 topic_id 倒序稳定分页。
"""

from collections.abc import Sequence
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import DateFilterKind, TopicDayBlockMatch

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotTopicDayBlockSearching:
    """在固定目录快照下按日期口径和字面关键词检索主题日块。"""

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
        literal_terms: Sequence[str],
        limit: int,
        *,
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        date_basis: DateFilterKind = DateFilterKind.ACQUIRE,
    ) -> tuple[tuple[TopicDayBlockMatch, ...], bool]:
        """按获知日期倒序分页返回命中的主题日块。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            literal_terms: 已规范化的非空字面关键词序列，满足 OR 匹配。
            limit: 本页最多返回的命中日块数。
            cursor: 上一页末条命中日块的 `(acquire_date, topic_id)`，首页为 None。
            start_date: 可选起始日期（含当天）。
            end_date: 可选结束日期（含当天）。
            date_basis: 日期筛选口径（获知日或发生日）。

        Returns:
            `(本页命中日块元组, 是否还有下一页)`。
        """
        rows = await self._reader.read_all_visible(
            character_id, snapshot_version, SnapshotMemoryType.TOPIC,
        )
        matches: list[TopicDayBlockMatch] = []
        for snapshot, document_version in rows:
            detail = self._reader.build_topic_detail(snapshot, document_version)
            for block in detail.document.collect_day_blocks():
                if not block.matches_date_range(start_date, end_date, date_basis):
                    continue
                if not block.contains_any_term(detail.title, literal_terms):
                    continue
                matches.append(TopicDayBlockMatch(
                    document_id=detail.document_id,
                    title=detail.title,
                    revision=detail.revision,
                    day_block=block,
                ))

        # 同一主题在同一获知日最多只有一个日块，因此 (acquire_date, document_id) 全局唯一且全序稳定。
        matches.sort(key=lambda item: (item.day_block.acquire_date, item.document_id), reverse=True)
        if cursor is not None:
            matches = [
                item for item in matches
                if (item.day_block.acquire_date, item.document_id) < cursor
            ]
        has_more = len(matches) > limit
        return tuple(matches[:limit]), has_more
