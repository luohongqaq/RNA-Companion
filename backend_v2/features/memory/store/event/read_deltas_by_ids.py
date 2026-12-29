"""按增量标识批量读取事件增量明细。

供 Topic 输入处理器取得同卡合并后的全部事件增量记录（含前后版本、获知日、
变更条目与结算状态）。
"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...domain.event.delta import EventDelta, EventDeltaKind, EventSettlementState
from ..orm_models import MemoryEventDeltaRow


class EventDeltaReading:
    """按创建时间顺序读取一批指定角色的事件增量详情。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 当前查询使用的 SQLite 异步会话。
        """
        self._session = session

    async def run(self, character_id: str, delta_ids: Sequence[str]) -> tuple[EventDelta, ...]:
        """按增量标识列表读取属于指定角色的事件增量。

        Args:
            character_id: 所属角色标识。
            delta_ids: 领取阶段固定的增量标识清单。

        Returns:
            按创建时间与标识升序排列的事件增量元组。
        """
        unique_ids = tuple(dict.fromkeys(delta_ids))
        if not unique_ids:
            return ()
        delta = MemoryEventDeltaRow
        rows = (
            await self._session.scalars(
                select(delta)
                .where(delta.character_id == character_id, delta.delta_id.in_(unique_ids))
                .order_by(delta.created_at, delta.delta_id)
            )
        ).all()
        return tuple(
            EventDelta(
                delta_id=row.delta_id,
                character_id=row.character_id,
                card_id=row.card_id,
                acquire_date=row.acquire_date,
                source_window_id=row.source_window_id,
                source_job_id=row.source_job_id,
                prev_revision=row.prev_revision,
                next_revision=row.next_revision,
                delta_kind=EventDeltaKind(row.delta_kind),
                changes=dict(row.changes_json),
                created_at=row.created_at,
                settlement_state=EventSettlementState(row.settlement_state),
                settled_topic_id=row.settled_topic_id,
                settled_at=row.settled_at,
            )
            for row in rows
        )
