"""在单笔事务内将到期热池独立事件卡移入冷池并从 MVCC 活跃快照移除。

由 `SQLiteMemoryStore.cool_event_cards()` 调用。冷却直接在同一写事务里把
`memory_event_cards.pool` 改为 `'cold'` 并关闭 `memory_snapshots` 活跃区间，
旧召回继续读原快照版本，新召回与后台生产均不再看到已冷却卡片。
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from ...domain.event.card import CardState
from ...domain.event.retention import EventCardCoolingResult
from ...domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from ..orm_models import MemoryEventCardRow
from ..snapshot.update_snapshot import SnapshotUpdating


class EventCardCooling:
    """在单笔写事务中将到期独立事件卡转入冷池并从 MVCC 活跃快照移除。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定由仓储管理的异步写会话。

        Args:
            session: 当前事务的异步写会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        card_ids: Sequence[str],
        now: datetime,
    ) -> EventCardCoolingResult:
        """复核热池独立资格后批量移入冷池，并同步推进目录快照版本。

        Args:
            character_id: 所属角色标识。
            card_ids: 排除近期召回命中后最终确认应冷却的事件卡标识序列。
            now: 本次冷却的统一时间戳（UTC）。

        Returns:
            包含实际冷却卡片标识与推进后快照版本的 `EventCardCoolingResult`。
        """
        unique_card_ids = tuple(dict.fromkeys(card_id for card_id in card_ids if card_id))
        if not unique_card_ids:
            return EventCardCoolingResult(character_id=character_id)

        utc_now = BackendTime.utc(now)
        card = MemoryEventCardRow
        cooled_card_ids: list[str] = []

        # 1. 复核每张卡片仍满足热池、独立、可遗忘条件后再置为冷池。
        for card_id in unique_card_ids:
            result = await self._session.execute(
                update(card)
                .where(
                    card.character_id == character_id,
                    card.card_id == card_id,
                    card.pool == "hot",
                    card.state == CardState.STAGED.value,
                    card.linked_topic_id.is_(None),
                    card.forgetfulness == 1,
                )
                .values(pool="cold", updated_at=utc_now)
            )
            if result.rowcount == 1:
                cooled_card_ids.append(card_id)

        if not cooled_card_ids:
            return EventCardCoolingResult(character_id=character_id)

        # 2. 在同一写事务内关闭这批卡片在 MVCC 目录快照中的活跃区间。
        snapshot_changes = [
            MemorySnapshotChange(
                memory_type=SnapshotMemoryType.EVENT,
                document_id=card_id,
                revision=None,
            )
            for card_id in cooled_card_ids
        ]
        snapshot_version = await SnapshotUpdating(self._session).run(
            character_id,
            snapshot_changes,
            utc_now,
        )
        return EventCardCoolingResult(
            character_id=character_id,
            cooled_card_ids=tuple(cooled_card_ids),
            snapshot_version=snapshot_version,
        )
