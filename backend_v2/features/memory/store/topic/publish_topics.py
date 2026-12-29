"""在激活事务内发布主题版本、绑定事件卡并结算取材时固定的增量。

由主题任务领取策略在核对租约后调用。先核对所有底稿，再写入整批变更。
正式版本指针与任务完成一起提交，后续召回按该指针筛选向量。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError

from ...domain.event.card import CardState
from ...domain.event.delta import EventSettlementState
from ...domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from ...domain.topic.index_representation import TopicIndexDocument
from ...domain.topic.progress import TopicJobProgress
from ..orm_models import (
    MemoryDocumentVersionRow, MemoryEventCardRow, MemoryEventDeltaRow, MemoryJobRow, MemoryTopicRow,
)
from ..snapshot.update_snapshot import SnapshotUpdating


class TopicPublication:
    """在当前写会话内处理同一角色的整批申请。"""

    def __init__(self, session: AsyncSession) -> None:
        """保留仓储提供的事务会话。

        Args:
            session: 已核对任务租约的写会话。
        """
        self._session = session

    async def run(self, row: MemoryJobRow, progress: TopicJobProgress, now: datetime) -> bool:
        """先验证快照，再原子发布，避免部分申请生效。

        Args:
            row: 持有租约的主题任务。
            progress: 审核、分段和索引都已完成的候选。
            now: 本次发布时间。

        Returns:
            底稿或卡片已经变化时返回 False，交给领取策略重新取材。
        """
        source = progress.review_source
        if not source or source.character_id != row.character_id or source.delta_ids != progress.delta_ids:
            raise StoredPayloadError("主题激活缺少对应的取材快照")
        snapshots = TopicIndexDocument.build_batch(progress)
        bases = {item.topic_id: item for item in source.base_topics}
        topics = {}
        for snapshot in snapshots:
            doc = snapshot.document
            if doc.character_id != row.character_id or doc.topic_id in topics:
                raise StoredPayloadError("同批主题重复或角色不符")
            current = await self._session.get(MemoryTopicRow, doc.topic_id)
            base = bases.get(doc.topic_id)
            if base is None:
                if current is not None:
                    return False
            elif (not current or current.character_id != row.character_id
                  or current.current_revision != base.revision or current.content_hash != base.content_hash
                  or current.pool != base.pool):
                return False
            topics[doc.topic_id] = current

        # 暂存卡也要核对，避免把已变化的卡按旧审核结论结算。未采用的历史卡不受影响。
        adopted = {card_id: app for app in progress.applications for card_id in app.card_ids}
        required = set(progress.card_ids) | set(adopted)
        cards = {}
        for card_id in required:
            card = await self._session.get(MemoryEventCardRow, card_id)
            linked = source.linked_topics.get(card_id)
            if (not card or card.character_id != row.character_id
                    or card.current_revision != source.card_revisions.get(card_id)
                    or card.linked_topic_id != linked
                    or card.state != (CardState.LINKED if linked else CardState.STAGED)):
                return False
            if linked and (card_id not in adopted or adopted[card_id].document.topic_id != linked):
                raise StoredPayloadError("已绑定事件卡不能改挂主题")
            cards[card_id] = card

        # 主动选取的五张卡只结算领取清单。被采用的历史卡可额外接管取材时在场的增量。
        expected = {delta_id: card_id for card_id in required
                    for delta_id in source.delta_ids_by_card.get(card_id, ())}
        batch_ids = {key for key, card_id in expected.items() if card_id in progress.card_ids}
        assessed = {key for key, card_id in expected.items() if card_id not in adopted}
        if batch_ids != set(progress.delta_ids) or assessed != set(progress.assessed_delta_ids):
            raise StoredPayloadError("主题审核未完整覆盖本批增量")
        delta = MemoryEventDeltaRow
        pending = (await self._session.scalars(select(delta).where(
            delta.character_id == row.character_id, delta.delta_id.in_(expected.keys()),
            delta.settlement_state == EventSettlementState.PENDING,
        ))).all()
        if len(pending) != len(expected) or any(expected[item.delta_id] != item.card_id for item in pending):
            return False

        # 以上任一核对失败都没有写入。下方各项与任务完成状态一起提交。
        snapshot_changes: list[MemorySnapshotChange] = []
        for snapshot in snapshots:
            self._publish_version(snapshot, topics[snapshot.document.topic_id], row.job_id, now)
            snapshot_changes.append(MemorySnapshotChange(
                memory_type=SnapshotMemoryType.TOPIC,
                document_id=snapshot.document.topic_id,
                revision=snapshot.revision,
                updated_at=now,
            ))
        for card_id, app in adopted.items():
            card = cards[card_id]
            card.state = CardState.LINKED.value
            card.linked_topic_id = app.document.topic_id
            card.updated_at = now
            snapshot_changes.append(MemorySnapshotChange(
                memory_type=SnapshotMemoryType.EVENT,
                document_id=card.card_id,
                revision=int(card.current_revision),
                linked_topic_id=app.document.topic_id,
                memory_date=card.acquire_date,
                updated_at=now,
            ))
        for item in pending:
            app = adopted.get(item.card_id)
            item.settled_at = now
            if app is None:
                item.settlement_state = EventSettlementState.ASSESSED.value
            else:
                item.settled_topic_id = app.document.topic_id
                item.settlement_state = (
                    EventSettlementState.EVIDENCE_ONLY if app.is_evidence_only else EventSettlementState.INTEGRATED
                ).value
        if snapshot_changes:
            await SnapshotUpdating(self._session).run(row.character_id, snapshot_changes, now)
        return True

    def _publish_version(
        self, snapshot: TopicIndexDocument, current: MemoryTopicRow | None, job_id: str, now: datetime,
    ) -> None:
        """追加不可变版本并移动正式指针，保留旧版供追溯。

        Args:
            snapshot: 已写入向量库的候选。
            current: 当前正式指针，新建时为空。
            job_id: 发布任务标识。
            now: 本次发布时间。
        """
        doc = snapshot.document
        if current is None:
            current = MemoryTopicRow(topic_id=doc.topic_id, character_id=doc.character_id,
                                     pool=snapshot.pool, created_at=now)
            self._session.add(current)
        self._session.add(MemoryDocumentVersionRow(
            document_id=doc.topic_id, kind="topic", revision=snapshot.revision,
            parent_revision=current.current_revision, content_hash=snapshot.content_hash,
            document_json=doc.to_json(), format_version=doc.format_version,
            source_fingerprint=snapshot.fingerprint, job_id=job_id, created_at=now,
        ))
        current.name = doc.name
        current.current_revision = snapshot.revision
        current.content_hash = snapshot.content_hash
        current.updated_at = current.published_at = now
