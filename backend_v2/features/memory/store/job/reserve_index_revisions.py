"""在写入向量前为事件卡和主题候选分配永久版本号。

执行器进入索引阶段时调用。SQLite 写事务登记随机版本号并保存任务快照，
重试时沿用同一清单，重新取材则只清空任务进度，已分配的号码不再使用。
"""

from dataclasses import replace
from secrets import randbelow

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError

from ...domain.event.progress import EventJobProgress
from ...domain.job import MemoryTaskKind
from ...domain.topic.progress import TopicJobProgress
from ..orm_models import MemoryDocumentVersionRow, MemoryJobRow, MemoryReservedRevisionRow


class IndexRevisionReservation:
    """在仓储提供的写会话中为整批候选领号。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定当前写会话。"""
        self._session = session

    async def run(self, job_id: str, attempt: int) -> EventJobProgress | TopicJobProgress | None:
        """核对执行代次并为索引阶段固定候选版本号。

        Args:
            job_id: 正在建立索引的事件或主题任务标识。
            attempt: 本次领取代次，防止旧执行者覆盖新进度。

        Returns:
            携带版本清单的进度，重试沿用已分配的号码。任务已失效时返回 None。

        Raises:
            StoredPayloadError: 任务类型不支持索引、候选重复或清单不一致。
        """
        row = await self._session.get(MemoryJobRow, job_id)
        if row is None or not row.is_running_attempt(attempt) or row.stage != "index":
            return None
        kind = MemoryTaskKind(row.job_type)
        progress = kind.restore_progress(row.result_json)
        if not isinstance(progress, (EventJobProgress, TopicJobProgress)):
            raise StoredPayloadError("当前任务不支持索引领号")
        ids = progress.candidate_ids()
        if len(set(ids)) != len(ids):
            raise StoredPayloadError("同批候选文档重复")
        if progress.candidate_revisions:
            if set(progress.candidate_revisions) != set(ids):
                raise StoredPayloadError("候选号与索引清单不匹配")
            return progress
        if not ids:
            return progress

        revisions = {identifier: await self._reserve(identifier) for identifier in ids}
        progress = replace(progress, candidate_revisions=revisions)
        row.result_json = kind.store_progress(progress, row.result_json)
        return progress

    async def _reserve(self, document_id: str) -> int:
        """为单份文档登记未使用过的随机版本号。

        Args:
            document_id: 事件卡或主题的永久标识。

        Returns:
            可由 JSON 安全传递的正整数。号码只标识版本，不表示发布时间顺序。
        """
        while True:
            revision = randbelow((1 << 53) - 1) + 1
            # 兼容迁移之后单独导入的正式版本。
            if await self._session.get(MemoryDocumentVersionRow, (document_id, revision)) is not None:
                continue
            result = await self._session.execute(
                insert(MemoryReservedRevisionRow)
                .values(document_id=document_id, revision=revision)
                .on_conflict_do_nothing()
                .returning(MemoryReservedRevisionRow.revision)
            )
            if result.scalar_one_or_none() is not None:
                return revision
