"""在固定目录快照中按日期范围和字面关键词倒序检索正式日记。

日记不建向量索引，本脚本在同一个短读事务内分批扫描快照锁定的历史日记版本，
在公开正文（标题和五栏正文，不含内部来源和原话）中做大小写不敏感 OR 匹配，
凑满本页上限加一条即停止扫描，避免一次性加载角色全部历史日记。
"""

from collections.abc import Sequence
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import DailyMemoryDetail

from ...domain.snapshot import SnapshotMemoryType
from .snapshot_reader import SnapshotReader


class SnapshotDailySearching:
    """在指定目录快照中按字面关键词分页检索正式日记。"""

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
        literal_terms: Sequence[str],
        limit: int,
        *,
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[tuple[DailyMemoryDetail, ...], bool]:
        """按日期倒序流式扫描快照内日记并返回命中关键词的一页详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            literal_terms: 已规范化的非空字面关键词序列，满足 OR 匹配。
            limit: 本页最多返回的命中日记篇数。
            cursor: 上一页末条命中日记的 `(memory_date, document_id)`，首页为 None。
            start_date: 可选最早归属日（含当天）。
            end_date: 可选最晚归属日（含当天）。

        Returns:
            `(本页命中日记详情元组, 是否还有更多命中结果)`。
        """
        # 1. 先校验目录版本可用性；空目录版本 0 直接返回，后续批次在同一读会话内不再重复查版本表。
        await self._reader.ensure_readable(character_id, snapshot_version)
        if snapshot_version == 0:
            return (), False

        matched_details: list[DailyMemoryDetail] = []
        scan_cursor = cursor
        batch_size = max(limit * 4, self.MIN_SCAN_BATCH_SIZE)

        # 2. 按日期倒序分批读取快照锁定的日记版本，凑满 limit + 1 条命中即停。
        while True:
            rows, has_more_in_catalog = await self._reader.read_page(
                character_id,
                snapshot_version,
                SnapshotMemoryType.DAILY,
                batch_size,
                cursor=scan_cursor,
                start_date=start_date,
                end_date=end_date,
                verify_version=False,
            )
            if not rows:
                break

            for snapshot, document_version in rows:
                detail = self._reader.build_daily_detail(snapshot, document_version)
                if detail.document.contains_any_term(literal_terms):
                    matched_details.append(detail)
                    if len(matched_details) > limit:
                        return tuple(matched_details[:limit]), True

            if not has_more_in_catalog:
                break

            last_snapshot, _ = rows[-1]
            assert last_snapshot.memory_date is not None
            scan_cursor = (last_snapshot.memory_date, last_snapshot.document_id)

        return tuple(matched_details), False
