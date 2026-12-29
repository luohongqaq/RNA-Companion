"""读取指定角色在归属日已发布的日记版本。

仓储用左连接区分首次生成和当前版本丢失。后者必须报错，否则续写时会
丢掉旧日记。正文及其来源由 DailyDocument 解析，随版本信息一起交给取材方。
"""

from datetime import date

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError

from ...domain.daily.document import DAILY_FORMAT_VERSION, DailyDocument, PublishedDaily
from ..orm_models import MemoryDailyRow, MemoryDocumentVersionRow


class PublishedDailyReading:
    """按日记当前版本指针读取续写底稿。"""

    def __init__(self, session: AsyncSession) -> None:
        """使用仓储提供的只读会话。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def run(self, character_id: str, memory_date: date) -> PublishedDaily | None:
        """校验版本和正文的一致性，缺少正式日记时返回 None。

        Args:
            character_id: 日记所属角色的标识。
            memory_date: 日记归属日，省略时保留整窗完整轮。

        Returns:
            正文及其当前版本标识和指纹，尚未发布时返回 None。

        Raises:
            StoredPayloadError: 当前版本缺失、格式不支持或正文与版本信息不符。
        """
        daily = MemoryDailyRow
        version = MemoryDocumentVersionRow
        # 左连接保留版本正文缺失的记录，避免把损坏的底稿当成首次生成。
        result = await self._session.execute(
            select(daily, version)
            .outerjoin(version, and_(
                version.document_id == daily.document_id,
                version.revision == daily.current_revision,
                version.kind == "daily",
            ))
            .where(daily.character_id == character_id, daily.memory_date == memory_date)
        )
        row = result.one_or_none()
        if row is None:
            return None

        current, body = row
        if body is None:
            raise StoredPayloadError("日记当前版本缺失。")
        if body.format_version != DAILY_FORMAT_VERSION:
            raise StoredPayloadError("不支持的日记正文格式版本。")
        # 对照正式记录和版本行核验正文，防止续写时使用错误的日期或内容。
        document = DailyDocument.from_stored(body.document_json)
        if document.memory_date != memory_date or document.title != current.title:
            raise StoredPayloadError("日记正文与当前日期或标题不一致。")
        if current.content_hash != body.content_hash or document.content_hash() != body.content_hash:
            raise StoredPayloadError("日记正文与当前版本的内容指纹不一致。")
        return PublishedDaily(current.document_id, body.revision, body.content_hash, document)
