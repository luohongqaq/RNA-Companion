"""读取可用于向量索引重建的全部正式事件卡。

供向量索引重建服务从 SQLite 读取全量或单角色的未废弃正式事件卡，逐条核对当前
版本号、归属与内容指纹一致后返回，随后由重建服务切分分区并写入 Qdrant。
"""

from dataclasses import replace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError

from ...domain.event.card import CardState, EventCard, PublishedEventCard
from ..orm_models import MemoryDocumentVersionRow, MemoryEventCardRow


class IndexableEventCardListing:
    """按全量或单角色读取已发布且未废弃的正式事件卡。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的数据库会话。
        """
        self._session = session

    async def run(self, character_id: str | None = None) -> tuple[PublishedEventCard, ...]:
        """读取所有需要建立向量索引的正式事件卡并核对指纹。

        Args:
            character_id: 指定角色标识时仅读取该角色，省略时读取全库。

        Returns:
            按角色、获知日和卡片标识有序排列的正式事件卡元组。

        Raises:
            StoredPayloadError: 正式事件卡缺少当前版本、归属异常或内容指纹不符。
        """
        card_row, version_row = MemoryEventCardRow, MemoryDocumentVersionRow
        stmt = (
            select(card_row, version_row)
            .outerjoin(version_row, (
                (version_row.document_id == card_row.card_id)
                & (version_row.revision == card_row.current_revision)
                & (version_row.kind == "event")
            ))
            .where(
                card_row.state != CardState.DISCARDED.value,
                card_row.current_revision.is_not(None),
            )
            .order_by(card_row.character_id, card_row.acquire_date, card_row.card_id)
        )
        if character_id is not None:
            stmt = stmt.where(card_row.character_id == character_id)

        rows = await self._session.execute(stmt)
        results: list[PublishedEventCard] = []
        for meta, version in rows:
            if version is None:
                raise StoredPayloadError(f"正式事件卡 {meta.card_id} 缺少当前正文版本")
            card = replace(EventCard.from_stored(version.document_json), forgetfulness=meta.forgetfulness)
            if card.card_id != meta.card_id or card.character_id != meta.character_id:
                raise StoredPayloadError(f"事件卡 {meta.card_id} 归属与登记信息不一致")
            digest = card.content_hash()
            if digest != version.content_hash or (meta.content_hash is not None and digest != meta.content_hash):
                raise StoredPayloadError(f"事件卡 {meta.card_id} 内容指纹与当前版本不一致")
            results.append(PublishedEventCard(
                card_id=meta.card_id,
                revision=version.revision,
                content_hash=digest,
                card=card,
                acquire_date=meta.acquire_date,
                state=CardState(meta.state),
                linked_topic_id=meta.linked_topic_id,
            ))
        return tuple(results)
