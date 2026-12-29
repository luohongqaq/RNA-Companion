"""按主题标识批量回表读取并核对正式主题。

供关联检索与 Topic 输入处理器核对当前正式版本和内容指纹，过滤未激活的孤立点
或已升版的旧点。
"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError

from ...domain.topic.document import TopicDocument
from ...domain.topic.generation import PublishedTopic
from ..orm_models import MemoryDocumentVersionRow, MemoryTopicRow


class TopicReading:
    """批量读取指定角色下若干正式主题的当前版本与正文。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 当前查询使用的 SQLite 异步会话。
        """
        self._session = session

    async def run(
        self, character_id: str, topic_ids: Sequence[str],
    ) -> dict[str, PublishedTopic]:
        """按主题标识集合回表并核对正文指纹。

        Args:
            character_id: 所属角色标识。
            topic_ids: 待读取的主题标识列表。

        Returns:
            以 topic_id 为键的正式主题映射。

        Raises:
            StoredPayloadError: 当前版本缺失、归属不符或正文指纹不一致。
        """
        unique_ids = tuple(dict.fromkeys(topic_ids))
        if not unique_ids:
            return {}
        topic_row, version_row = MemoryTopicRow, MemoryDocumentVersionRow
        rows = await self._session.execute(
            select(topic_row, version_row)
            .outerjoin(version_row, (
                (version_row.document_id == topic_row.topic_id)
                & (version_row.revision == topic_row.current_revision)
                & (version_row.kind == "topic")
            ))
            .where(
                topic_row.character_id == character_id,
                topic_row.topic_id.in_(unique_ids),
            )
        )
        topics: dict[str, PublishedTopic] = {}
        for meta, version in rows:
            if version is None:
                raise StoredPayloadError(f"正式主题 {meta.topic_id} 缺少当前正文版本")
            document = TopicDocument.from_stored(version.document_json)
            if document.topic_id != meta.topic_id or document.character_id != character_id:
                raise StoredPayloadError(f"主题 {meta.topic_id} 归属与登记信息不一致")
            digest = document.content_hash()
            if digest != version.content_hash or digest != meta.content_hash:
                raise StoredPayloadError(f"主题 {meta.topic_id} 内容指纹与当前版本不一致")
            topics[meta.topic_id] = PublishedTopic(
                topic_id=meta.topic_id,
                revision=version.revision,
                content_hash=digest,
                document=document,
                pool=meta.pool,
            )
        return topics
