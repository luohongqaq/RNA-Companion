"""按窗口读最新一份摘要。

压缩仓储在读会话中调用本脚本，将已保存的摘要还原为内部快照。
窗口交接需要的公开状态由 read_compaction_state 单独查询。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.summary import SummarySnapshot
from .orm_models import ContextSnapshotRow


class SummarySnapshotReading:
    """按窗口读最新一份摘要。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于查询摘要快照。"""
        self._session = session

    async def read_latest_ready_snapshot(self, window_id: str) -> SummarySnapshot | None:
        """读一个窗口最新一份 ready 摘要。

        Args:
            window_id: 窗口标识。

        Returns:
            最新的摘要；还没有时为 None。
        """

        row = await self._session.scalar(
            select(ContextSnapshotRow)
            .where(
                ContextSnapshotRow.window_id == window_id,
                ContextSnapshotRow.state == "ready",
            )
            .order_by(ContextSnapshotRow.through_turn_seq.desc())
            .limit(1)
        )
        return self._to_value(row)

    async def read_latest_published_snapshot(self, predecessor_id: str) -> SummarySnapshot | None:
        """读前驱窗口最新一份已发布摘要。

        摘要可能在后继窗口已经开始之后才写出来，所以这里不看"采用"状态：
        只要前驱有一份生成好的摘要，后继就用最新那一份。

        Args:
            predecessor_id: 前驱窗口标识。

        Returns:
            前驱最新的已发布摘要；还没有时为 None。
        """

        row = await self._session.scalar(
            select(ContextSnapshotRow)
            .where(
                ContextSnapshotRow.window_id == predecessor_id,
                ContextSnapshotRow.state.in_(("ready", "adopted")),
            )
            .order_by(ContextSnapshotRow.through_turn_seq.desc())
            .limit(1)
        )
        return self._to_value(row)

    async def read_snapshot_by_id(self, snapshot_id: str) -> SummarySnapshot | None:
        """按标识读指定版本的快照，不过滤发布状态。

        指定快照的调用方要自己判断它还能不能用：不存在、属于别的窗口、已经
        被丢弃，分别对应不同的来源错误。

        Args:
            snapshot_id: 快照标识。

        Returns:
            快照；不存在时为 None。
        """

        row = await self._session.scalar(
            select(ContextSnapshotRow).where(
                ContextSnapshotRow.snapshot_id == snapshot_id,
            )
        )
        return self._to_value(row)

    @staticmethod
    def _to_value(row: ContextSnapshotRow | None) -> SummarySnapshot | None:
        """将快照行转换为模块内的值对象。"""
        if row is None:
            return None
        return SummarySnapshot(
            snapshot_id=row.snapshot_id,
            window_id=row.window_id,
            summary_text=row.summary_text,
            summary_json={key: SummarySnapshotReading._restore_summary(value) for key, value in (row.summary_json or {}).items()},
            from_turn_seq=row.from_turn_seq,
            through_turn_seq=row.through_turn_seq,
            content_hash=row.content_hash,
            state=row.state,
        )

    @staticmethod
    def _restore_summary(value: object) -> object:
        """仅转换旧快照的来源引用，保留正文、哈希及模型输出的严格校验。"""
        if isinstance(value, list):
            return [SummarySnapshotReading._restore_summary(item) for item in value]
        if isinstance(value, dict):
            if set(value) == {"turn_id", "revision", "session_id"}:
                return {
                    "turn_id": value["turn_id"],
                    "revision": value["revision"],
                    "window_id": value["session_id"],
                }
            return {key: SummarySnapshotReading._restore_summary(item) for key, item in value.items()}
        return value
