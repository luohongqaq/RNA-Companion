"""按文档标识读取指定角色的正式主题详情或当前版本号。

详情查询联表核对当前版本指针、角色归属与内容指纹，仅投影有效可见时间线条目与
可见分段，过滤内部来源回合与证据原话；版本号查询只读主表。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import MemoryDocumentKind, TopicMemoryDetail
from shared.errors import NotFoundError, StoredPayloadError

from ...domain.topic.document import TopicDocument
from ..orm_models import MemoryDocumentVersionRow, MemoryTopicRow


class TopicMemoryDetailReading:
    """读取单个正式主题的公开详情或当前版本号。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._session = session

    async def run(self, character_id: str, document_id: str) -> TopicMemoryDetail:
        """按主题标识读取并校验正式主题，返回强类型公开详情。

        Args:
            character_id: 所属角色标识。
            document_id: 正式主题标识。

        Returns:
            仅含有效可见条目与可见分段的公开主题详情。

        Raises:
            NotFoundError: 主题不存在或不属于该角色。
            StoredPayloadError: 当前版本缺失、归属不符或内容指纹不一致。
        """
        topic, version = MemoryTopicRow, MemoryDocumentVersionRow
        row = (
            await self._session.execute(
                select(topic, version)
                .outerjoin(version, (
                    (version.document_id == topic.topic_id)
                    & (version.revision == topic.current_revision)
                    & (version.kind == MemoryDocumentKind.TOPIC.value)
                ))
                .where(topic.character_id == character_id, topic.topic_id == document_id)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError(f"主题 {document_id} 不存在")
        meta, ver = row
        if ver is None:
            raise StoredPayloadError(f"正式主题 {document_id} 缺少当前正文版本")
        doc = TopicDocument.from_stored(ver.document_json)
        if doc.topic_id != meta.topic_id or doc.character_id != character_id:
            raise StoredPayloadError(f"主题 {document_id} 归属与登记信息不一致")
        digest = doc.content_hash()
        if digest != ver.content_hash or digest != meta.content_hash:
            raise StoredPayloadError(f"正式主题 {document_id} 内容指纹与当前版本不一致")
        return TopicMemoryDetail(
            document_id=meta.topic_id,
            character_id=meta.character_id,
            title=meta.name,
            revision=ver.revision,
            updated_at=meta.updated_at,
            document=doc.to_public_content(),
        )

    async def read_revision(self, character_id: str, document_id: str) -> int:
        """轻量读取指定角色下某个正式主题的当前版本号。

        Args:
            character_id: 所属角色标识。
            document_id: 正式主题标识。

        Returns:
            当前正式版本号。

        Raises:
            NotFoundError: 主题不存在或不属于该角色。
        """
        revision = await self._session.scalar(
            select(MemoryTopicRow.current_revision).where(
                MemoryTopicRow.character_id == character_id,
                MemoryTopicRow.topic_id == document_id,
            )
        )
        if revision is None:
            raise NotFoundError(f"主题 {document_id} 不存在")
        return int(revision)
