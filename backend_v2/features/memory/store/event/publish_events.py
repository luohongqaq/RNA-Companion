"""原子发布事件卡正式版本、事件增量与窗口完成标记。

激活阶段复用阶段提交的 SQLite 写事务。事务内再次核对取材窗口与同日正式卡，
确认未发生并发变化后，一次性写入正式卡片、版本正文、事件增量和完成标记；
零卡变更同样标记本批取材窗口已完成。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError
from shared.ids import IdGenerator

from ...domain.event.card import CardState, EVENT_CARD_FORMAT_VERSION, PublishedEventCard
from ...domain.event.delta import EventDeltaKind, EventSettlementState
from ...domain.event.extraction import EventCardResult
from ...domain.event.generation import EventReviewSource
from ...domain.event.progress import EventJobProgress
from ...domain.job import MemoryTaskKind
from ...domain.registration import MemoryChain
from ...domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from ..job.read_pending_windows import PendingWindowReading
from ..orm_models import MemoryDocumentVersionRow, MemoryEventCardRow, MemoryEventDeltaRow, MemoryJobRow
from ..snapshot.update_snapshot import SnapshotUpdating
from .read_same_day_cards import SameDayEventCardsReading


class EventPublication:
    """在同一写事务内完成事件卡、版本、增量和窗口完成标记的落库。"""

    def __init__(self, session: AsyncSession) -> None:
        """让事件发布与阶段提交共用一个数据库事务。

        Args:
            session: 当前阶段提交的写会话。
        """
        self._session = session

    async def run(self, row: MemoryJobRow, progress: EventJobProgress, now: datetime) -> bool:
        """复核来源窗口和同日正式卡，确认未变后原子发布本批事件卡。

        Args:
            row: 正在激活的事件任务行。
            progress: 含生成快照和审核结果的事件进度。
            now: 统一的发布时间（UTC）。

        Returns:
            完成发布返回 True；来源窗口或同日底稿已变返回 False（交由策略退回重算）。

        Raises:
            StoredPayloadError: 进度快照缺失、归属不符或版本基线损坏。
        """
        source = progress.review_source
        if source is None or progress.cards is None or progress.acquire_date is None:
            raise StoredPayloadError("事件激活缺少生成快照或审核结果")
        if (
            source.character_id != row.character_id
            or source.acquire_date != progress.acquire_date
            or source.acquire_date.isoformat() != row.dedupe_key
        ):
            raise StoredPayloadError("事件快照与登记的角色或获知日不符")

        pending = await PendingWindowReading(self._session).run(
            row.job_id, MemoryTaskKind.EXTRACT_EVENTS, MemoryChain.EVENT,
        )
        if pending != source.source_window_ids:
            return False

        current = await SameDayEventCardsReading(self._session).run(row.character_id, source.acquire_date)
        if current != source.same_day_cards:
            return False

        same_day_by_id = {item.card_id: item for item in current}
        snapshot_changes: list[MemorySnapshotChange] = []
        for item in progress.cards:
            revision = progress.candidate_revisions.get(item.card.card_id)
            change = await self._apply_card(
                row, item, same_day_by_id.get(item.card.card_id), source, now, revision,
            )
            if change is not None:
                snapshot_changes.append(change)

        # 零卡变更也必须标记覆盖窗口完成，避免前序退避窗口被重复提取。
        job = MemoryJobRow
        result = await self._session.execute(
            update(job).where(
                job.job_type == row.job_type,
                job.target_key == row.target_key,
                job.character_id == row.character_id,
                job.scope == row.scope,
                job.window_id.in_(pending),
                job.completed_by.is_(None),
            ).values(completed_by=row.job_id, updated_at=now)
        )
        if result.rowcount != len(pending):
            raise StoredPayloadError("事件完成标记与取材窗口数量不符")
        if snapshot_changes:
            await SnapshotUpdating(self._session).run(row.character_id, snapshot_changes, now)
        return True

    async def _apply_card(
        self,
        row: MemoryJobRow,
        item: EventCardResult,
        base: PublishedEventCard | None,
        source: EventReviewSource,
        now: datetime,
        revision: int | None,
    ) -> MemorySnapshotChange | None:
        """按变更类型写入单张事件卡的正式表、版本表和增量表。

        Args:
            row: 当前激活的事件任务行。
            item: 单张审核后的事件卡及其变更摘要。
            base: 事务内刚复核的同日原卡，新建时为 None。
            source: 已核对的获知日和回合来源快照。
            now: 统一的发布时间（UTC）。
            revision: 本次已写入向量的版本号，未升版时为空。

        Returns:
            独立事件卡发生正文变更时返回目录更新项；仅补证或已绑定卡续写返回 None。

        Raises:
            StoredPayloadError: 变更类型与原卡存在性或版本状态冲突。
        """
        card = item.card.fill_entry_ids()
        digest = card.content_hash()
        acquire_day = source.acquire_date
        if item.delta_kind in (EventDeltaKind.CREATE, EventDeltaKind.UPDATE):
            if revision is None or (base and revision == base.revision):
                raise StoredPayloadError("事件卡候选版本号无效")

        if item.delta_kind is EventDeltaKind.CREATE:
            if base is not None:
                raise StoredPayloadError(f"新建事件卡 {card.card_id} 已存在于正式表")
            self._session.add(MemoryEventCardRow(
                card_id=card.card_id,
                character_id=row.character_id,
                name=card.name,
                state=CardState.STAGED.value,
                current_revision=revision,
                content_hash=digest,
                forgetfulness=card.forgetfulness,
                published_at=now,
                created_at=now,
                updated_at=now,
                acquire_date=acquire_day,
            ))
            self._session.add(MemoryDocumentVersionRow(
                document_id=card.card_id,
                revision=revision,
                kind="event",
                parent_revision=None,
                content_hash=digest,
                document_json=card.to_json(),
                format_version=EVENT_CARD_FORMAT_VERSION,
                job_id=row.job_id,
                created_at=now,
            ))
            self._add_delta(row, base, revision, item, source, now)
            return MemorySnapshotChange(
                memory_type=SnapshotMemoryType.EVENT,
                document_id=card.card_id,
                revision=revision,
                memory_date=acquire_day,
                updated_at=now,
            )

        if base is None:
            raise StoredPayloadError(f"续写事件卡 {card.card_id} 缺少正式记录")
        card_row = await self._session.get(MemoryEventCardRow, card.card_id)
        if card_row is None:
            raise StoredPayloadError(f"正式事件卡 {card.card_id} 行不存在")

        if item.delta_kind is EventDeltaKind.UPDATE:
            next_revision = revision
            card_row.name = card.name
            card_row.current_revision = next_revision
            card_row.content_hash = digest
            card_row.forgetfulness = card.forgetfulness
            card_row.published_at = card_row.updated_at = now
            self._session.add(MemoryDocumentVersionRow(
                document_id=card.card_id,
                revision=next_revision,
                kind="event",
                parent_revision=base.revision,
                content_hash=digest,
                document_json=card.to_json(),
                format_version=EVENT_CARD_FORMAT_VERSION,
                job_id=row.job_id,
                created_at=now,
            ))
            self._add_delta(row, base, next_revision, item, source, now)
            # 已绑定卡产生的新正文在 Topic 结算前不得泄露到召回目录，继续保留旧已结算映射。
            if card_row.state != CardState.STAGED.value:
                return None
            return MemorySnapshotChange(
                memory_type=SnapshotMemoryType.EVENT,
                document_id=card.card_id,
                revision=next_revision,
                memory_date=acquire_day,
                updated_at=now,
            )

        if item.delta_kind is EventDeltaKind.EVIDENCE_ONLY:
            if digest != base.content_hash:
                raise StoredPayloadError(f"仅补证事件卡 {card.card_id} 正文指纹发生变化")
            version_row = await self._session.get(MemoryDocumentVersionRow, (card.card_id, base.revision))
            if version_row is None:
                raise StoredPayloadError(f"事件卡 {card.card_id} 当前正文版本缺失")
            # 仅补证不升正文版本，但需把新增来源与原话写回当前版本正文，供下次基线复核。
            version_row.document_json = card.to_json()
            card_row.forgetfulness = card.forgetfulness
            card_row.updated_at = now
            self._add_delta(row, base, base.revision, item, source, now)
            return None

        # delta_kind is None：仅调整淡忘属性，不升版、不产生事件增量。
        card_row.forgetfulness = card.forgetfulness
        card_row.updated_at = now
        return None

    def _add_delta(
        self,
        row: MemoryJobRow,
        base: PublishedEventCard | None,
        next_revision: int,
        item: EventCardResult,
        source: EventReviewSource,
        now: datetime,
    ) -> None:
        """写入一条待 Topic 结算的事件增量记录。

        Args:
            row: 本次发布的事件任务行。
            base: 变更前的正式卡，新建时为空。
            next_revision: 变更后的正文版本号。
            item: 本张卡的变更摘要。
            source: 生成时保存的回合与窗口对应关系。
            now: 增量创建时间（UTC）。
        """
        assert item.delta_kind is not None
        # 补证不会升正文版本，增量必须单独保存这一次新增的证据。
        previous = {e.entry_id: set(e.source_turn_ids) for e in base.card.collect_entries()} if base else {}
        added = {}
        for entry in item.card.collect_entries():
            if entry.entry_id in item.changed_entry_ids:
                old_refs = previous.get(entry.entry_id, set())
                added[entry.entry_id] = [ref for ref in entry.source_turn_ids if ref not in old_refs]

        # 补提任务可能跨窗。只归属实际被这张卡引用的窗口，顺序沿用原文。
        refs = {ref for values in added.values() for ref in values}
        windows = {
            turn: window for turn, window in zip(source.numbering.turn_ids, source.turn_window_ids, strict=True)
            if turn in refs
        }
        if not refs or windows.keys() != refs:
            raise StoredPayloadError("事件增量缺少可追溯的新增证据")
        source_window_ids = list(dict.fromkeys(windows.values()))
        self._session.add(MemoryEventDeltaRow(
            delta_id=IdGenerator.new("event_delta"),
            character_id=row.character_id,
            card_id=item.card.card_id,
            acquire_date=source.acquire_date,
            source_window_id=source_window_ids[0],
            source_job_id=row.job_id,
            prev_revision=base.revision if base else None,
            next_revision=next_revision,
            delta_kind=item.delta_kind.value,
            changes_json={
                "changed_entry_ids": list(item.changed_entry_ids),
                "source_window_ids": source_window_ids,
                "added_source_turn_ids": added,
                "turn_window_ids": windows,
                "acquire_date": source.acquire_date.isoformat(),
            },
            settlement_state=EventSettlementState.PENDING.value,
            created_at=now,
        ))
