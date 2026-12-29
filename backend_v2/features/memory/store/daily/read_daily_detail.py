"""按文档标识读取指定角色的正式日记详情或当前版本号。

详情查询联表核对当前版本指针与内容指纹，并投影为不含内部来源回合与证据原话的
强类型公开契约；版本号查询只读主表，不加载正文 JSON。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import DailyMemoryDetail, MemoryDocumentKind
from shared.errors import NotFoundError, StoredPayloadError

from ...domain.daily.document import DailyDocument
from ..orm_models import MemoryDailyRow, MemoryDocumentVersionRow


class DailyMemoryDetailReading:
    """读取单篇正式日记的公开详情或当前版本号。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的只读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._session = session

    async def run(self, character_id: str, document_id: str) -> DailyMemoryDetail:
        """按文档标识读取并校验正式日记，返回强类型公开详情。

        Args:
            character_id: 所属角色标识。
            document_id: 正式日记文档标识。

        Returns:
            已通过指纹校验并剔除内部证据的日记详情。

        Raises:
            NotFoundError: 日记不存在或不属于该角色。
            StoredPayloadError: 当前版本缺失或正文内容指纹不一致。
        """
        daily, version = MemoryDailyRow, MemoryDocumentVersionRow
        row = (
            await self._session.execute(
                select(daily, version)
                .outerjoin(version, (
                    (version.document_id == daily.document_id)
                    & (version.revision == daily.current_revision)
                    & (version.kind == MemoryDocumentKind.DAILY.value)
                ))
                .where(daily.character_id == character_id, daily.document_id == document_id)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError(f"日记 {document_id} 不存在")
        meta, ver = row
        if ver is None:
            raise StoredPayloadError(f"正式日记 {document_id} 缺少当前正文版本")
        doc = DailyDocument.from_stored(ver.document_json)
        digest = doc.content_hash()
        if digest != ver.content_hash or digest != meta.content_hash:
            raise StoredPayloadError(f"正式日记 {document_id} 内容指纹与当前版本不一致")
        return DailyMemoryDetail(
            document_id=meta.document_id,
            character_id=meta.character_id,
            memory_date=meta.memory_date,
            title=meta.title,
            revision=ver.revision,
            updated_at=meta.updated_at,
            document=doc.to_public_content(),
        )

    async def read_revision(self, character_id: str, document_id: str) -> int:
        """轻量读取指定角色下某篇正式日记的当前版本号。

        Args:
            character_id: 所属角色标识。
            document_id: 正式日记文档标识。

        Returns:
            当前正式版本号。

        Raises:
            NotFoundError: 日记不存在或不属于该角色。
        """
        revision = await self._session.scalar(
            select(MemoryDailyRow.current_revision).where(
                MemoryDailyRow.character_id == character_id,
                MemoryDailyRow.document_id == document_id,
            )
        )
        if revision is None:
            raise NotFoundError(f"日记 {document_id} 不存在")
        return int(revision)
