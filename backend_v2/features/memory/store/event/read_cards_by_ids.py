"""按卡片标识批量回表读取并核对正式事件卡。

供关联检索在拿到 Qdrant 粗排命中后，一次性回表校验当前版本、内容指纹、
卡片状态和主题归属，过滤未激活的孤立点或已升版的旧点。
"""

from collections.abc import Sequence
from dataclasses import replace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError

from ...domain.event.card import CardState, EventCard
from ...domain.event.retrieval import StoredEventCardRecord
from ..orm_models import MemoryDocumentVersionRow, MemoryEventCardRow, MemoryEventDeltaRow


class EventCardReading:
    """批量读取指定角色下若干事件卡的正式版本与状态。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次回表查询使用的只读会话。

        Args:
            session: 由仓储管理的数据库会话。
        """
        self._session = session

    async def run(
        self, character_id: str, card_ids: Sequence[str],
    ) -> dict[str, StoredEventCardRecord]:
        """按卡片标识集合回表并核对当前正文与指纹。

        不存在、跨角色、已废弃或尚未发布正式版本的卡片不返回。

        Args:
            character_id: 所属角色标识。
            card_ids: 待核对的卡片标识列表。

        Returns:
            以 card_id 为键的正式事件卡记录映射。

        Raises:
            StoredPayloadError: 正式卡缺少对应版本行，或正文与登记指纹不一致。
        """
        unique_ids = tuple(dict.fromkeys(card_ids))
        if not unique_ids:
            return {}
        card_row, version_row = MemoryEventCardRow, MemoryDocumentVersionRow
        rows = await self._session.execute(
            select(card_row, version_row)
            .outerjoin(version_row, (
                (version_row.document_id == card_row.card_id)
                & (version_row.revision == card_row.current_revision)
                & (version_row.kind == "event")
            ))
            .where(
                card_row.character_id == character_id,
                card_row.card_id.in_(unique_ids),
                card_row.state != CardState.DISCARDED.value,
                card_row.current_revision.is_not(None),
            )
        )
        # 历史卡可能随本批一起被采用。固定具体增量，避免结算取材之后才补入的证据。
        delta = MemoryEventDeltaRow
        pending_by_card = {}
        for card_id, delta_id in await self._session.execute(
            select(delta.card_id, delta.delta_id).where(
                delta.character_id == character_id, delta.card_id.in_(unique_ids),
                delta.settlement_state == "pending",
            ).order_by(delta.created_at, delta.delta_id)
        ):
            pending_by_card.setdefault(card_id, []).append(delta_id)
        records: dict[str, StoredEventCardRecord] = {}
        for meta, version in rows:
            if version is None:
                raise StoredPayloadError(f"正式事件卡 {meta.card_id} 缺少当前正文版本")
            card = replace(EventCard.from_stored(version.document_json), forgetfulness=meta.forgetfulness)
            if card.card_id != meta.card_id or card.character_id != character_id:
                raise StoredPayloadError(f"事件卡 {meta.card_id} 归属与登记信息不一致")
            digest = card.content_hash()
            if digest != version.content_hash or (meta.content_hash is not None and digest != meta.content_hash):
                raise StoredPayloadError(f"事件卡 {meta.card_id} 内容指纹与当前版本不一致")
            records[meta.card_id] = StoredEventCardRecord(
                card_id=meta.card_id,
                character_id=character_id,
                revision=version.revision,
                content_hash=digest,
                state=CardState(meta.state),
                linked_topic_id=meta.linked_topic_id,
                acquire_date=meta.acquire_date,
                card=card, pool=meta.pool,
                pending_delta_ids=tuple(pending_by_card.get(meta.card_id, ())),
            )
        return records
