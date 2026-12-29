"""读取可用于向量索引重建的全部正式主题。

供向量索引重建服务从 SQLite 读取全量或单角色的正式主题，逐条核对当前版本号、
归属与内容指纹一致后返回，随后由重建服务切分整题、阶段与日块分区并写入 Qdrant。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError

from ...domain.topic.document import TopicDocument
from ...domain.topic.generation import PublishedTopic
from ..orm_models import MemoryDocumentVersionRow, MemoryTopicRow


class IndexableTopicListing:
    """按全量或单角色读取已发布的正式主题。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的数据库会话。
        """
        self._session = session

    async def run(self, character_id: str | None = None) -> tuple[PublishedTopic, ...]:
        """读取所有需要建立向量索引的正式主题并核对指纹。

        Args:
            character_id: 指定角色标识时仅读取该角色，省略时读取全库。

        Returns:
            按角色和主题标识有序排列的正式主题元组。

        Raises:
            StoredPayloadError: 正式主题缺少当前版本、归属异常或内容指纹不符。
        """
        topic_row, version_row = MemoryTopicRow, MemoryDocumentVersionRow
        stmt = (
            select(topic_row, version_row)
            .outerjoin(version_row, (
                (version_row.document_id == topic_row.topic_id)
                & (version_row.revision == topic_row.current_revision)
                & (version_row.kind == "topic")
            ))
            .order_by(topic_row.character_id, topic_row.topic_id)
        )
        if character_id is not None:
            stmt = stmt.where(topic_row.character_id == character_id)

        rows = await self._session.execute(stmt)
        results: list[PublishedTopic] = []
        for meta, version in rows:
            if version is None:
                raise StoredPayloadError(f"正式主题 {meta.topic_id} 缺少当前正文版本")
            document = TopicDocument.from_stored(version.document_json)
            if document.topic_id != meta.topic_id or document.character_id != meta.character_id:
                raise StoredPayloadError(f"主题 {meta.topic_id} 归属与登记信息不一致")
            digest = document.content_hash()
            if digest != version.content_hash or digest != meta.content_hash:
                raise StoredPayloadError(f"主题 {meta.topic_id} 内容指纹与当前版本不一致")
            results.append(PublishedTopic(
                topic_id=meta.topic_id,
                revision=version.revision,
                content_hash=digest,
                document=document,
                pool=meta.pool,
            ))
        return tuple(results)
