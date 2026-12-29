"""发布日记版本并标记本次实际处理的窗口。

发布阶段复用任务提交事务。任一写入失败都会回滚，前序任务保留重试机会。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import PermanentFailure, StoredPayloadError
from shared.ids import IdGenerator

from ...domain.daily.document import DAILY_FORMAT_VERSION
from ...domain.daily.progress import DailyJobProgress, DailyRevisionRef
from ...domain.job import MemoryTaskKind
from ...domain.registration import MemoryChain
from ...domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from ..job.read_pending_windows import PendingWindowReading
from ..orm_models import MemoryDailyRow, MemoryDocumentVersionRow, MemoryJobRow
from ..snapshot.update_snapshot import SnapshotUpdating
from .read_published_daily import PublishedDailyReading


class DailyPublication:
    """把审核通过的候选、版本指针与日记完成标记一起写入。"""

    def __init__(self, session: AsyncSession) -> None:
        """让日记发布与阶段提交共用一个事务。

        Args:
            session: 当前阶段提交的写会话。
        """
        self._session = session

    async def run(self, row: MemoryJobRow, progress: DailyJobProgress, now: datetime) -> bool:
        """复核正式版本和取材范围，任一变化都要求重新生成。

        Args:
            row: 正在发布的任务。
            progress: 含生成快照的日记进度。
            now: 统一的发布时间。

        Returns:
            是否完成发布写入。

        Raises:
            StoredPayloadError: 登记日期、审核快照或窗口完成标记异常。
            PermanentFailure: 续写候选会清空已有日记正文。
        """
        if row.dedupe_key != progress.memory_date.isoformat():
            raise StoredPayloadError("日记发布日期与登记日期不符")
        document = progress.get_candidate()
        base = await PublishedDailyReading(self._session).run(row.character_id, progress.memory_date)
        ref = DailyRevisionRef(base.document_id, base.revision, base.content_hash) if base else None
        if ref != progress.base_daily_ref:
            return False
        pending = await PendingWindowReading(self._session).run(
            row.job_id, MemoryTaskKind.CREATE_DAILY, MemoryChain.DAILY,
        )
        # 生成后可能补登旧窗，不能给候选没有处理过的材料打勾。
        covered = base.document.source_window_ids if base else ()
        if set(document.source_window_ids) != set(covered).union(pending):
            return False

        # 先排除过期候选，再检查最终正文。失败时不写新版本，也不标记窗口已完成。
        if base is not None and base.document.has_entries() and not document.has_entries():
            raise PermanentFailure("续写不能清空已有日记正文", error_type="EmptyDailyContinuation")

        if base is None:
            daily = MemoryDailyRow(
                document_id=IdGenerator.new("daily"), character_id=row.character_id,
                memory_date=progress.memory_date, created_at=now,
            )
            self._session.add(daily)
        else:
            daily = await self._session.get(MemoryDailyRow, base.document_id)
        daily.current_revision = base.revision + 1 if base else 1
        daily.title = document.title
        daily.content_hash = document.content_hash()
        daily.published_at = daily.updated_at = now
        self._session.add(MemoryDocumentVersionRow(
            document_id=daily.document_id, revision=daily.current_revision, kind="daily",
            parent_revision=base.revision if base else None, content_hash=daily.content_hash,
            document_json=document.to_json(), format_version=DAILY_FORMAT_VERSION,
            job_id=row.job_id, created_at=now,
        ))

        # 只记录实际发布者，前序任务的失败原因、代次与重试时间原样保留。
        job = MemoryJobRow
        result = await self._session.execute(
            update(job).where(
                job.job_type == row.job_type, job.target_key == row.target_key,
                job.character_id == row.character_id, job.scope == row.scope,
                job.window_id.in_(pending), job.completed_by.is_(None),
            ).values(completed_by=row.job_id, updated_at=now)
        )
        if result.rowcount != len(pending):
            raise StoredPayloadError("日记完成标记与取材窗口数量不符")
        await SnapshotUpdating(self._session).run(
            row.character_id,
            [MemorySnapshotChange(
                memory_type=SnapshotMemoryType.DAILY,
                document_id=daily.document_id,
                revision=daily.current_revision,
                memory_date=daily.memory_date,
                updated_at=now,
            )],
            now,
        )
        return True
