"""按角色和获知日读取同日已发布的正式事件卡。

只读取当前未废弃且已有正式版本的卡片，核对版本号与内容指纹一致后返回，
供事件提取时比对新建、续写、补证或更正。
"""

from dataclasses import replace
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError

from ...domain.event.card import CardState, EventCard, PublishedEventCard
from ..orm_models import MemoryDocumentVersionRow, MemoryEventCardRow


class SameDayEventCardsReading:
    """读取指定角色在某个获知日下的全部正式事件卡。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的数据库会话。
        """
        self._session = session

    async def run(self, character_id: str, acquire_date: date) -> tuple[PublishedEventCard, ...]:
        """按创建时间顺序返回同日已发布的正式事件卡。

        Args:
            character_id: 角色标识。
            acquire_date: 事件获知日（每轮首条用户消息本地日）。

        Returns:
            通过指纹核对的正式卡片元组，当日没有卡片时返回空元组。

        Raises:
            StoredPayloadError: 当前版本缺失、正文损坏或指纹与登记信息不符。
        """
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
                card_row.acquire_date == acquire_date,
                card_row.state != CardState.DISCARDED.value,
                card_row.current_revision.is_not(None),
            )
            .order_by(card_row.created_at, card_row.card_id)
        )
        results = []
        for card_meta, version in rows:
            if version is None:
                raise StoredPayloadError("正式事件卡缺少当前正文版本")
            card = EventCard.from_stored(version.document_json)
            # 仅调整保留策略不生成新正文版本，以当前卡片属性为准。
            card = replace(card, forgetfulness=card_meta.forgetfulness)
            if card.card_id != card_meta.card_id or card.character_id != character_id:
                raise StoredPayloadError("事件卡归属与当前登记信息不一致")
            digest = card.content_hash()
            if digest != version.content_hash or (
                card_meta.content_hash is not None and digest != card_meta.content_hash
            ):
                raise StoredPayloadError("事件卡内容指纹与当前版本不一致")
            results.append(PublishedEventCard(
                card_id=card_meta.card_id,
                revision=version.revision,
                content_hash=digest,
                card=card,
                acquire_date=acquire_date,
                state=CardState(card_meta.state),
                linked_topic_id=card_meta.linked_topic_id,
            ))
        return tuple(results)
