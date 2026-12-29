"""确定本次生产任务需要覆盖的未完成窗口。

日记和事件按日、画像按角色共用封存顺序。只读任务与窗口标识，
不恢复前序任务的进度。
"""

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from shared.errors import StoredPayloadError
from shared.jobs import Phase

from ...domain.job import MemoryTaskKind
from ...domain.registration import MemoryChain
from ..orm_models import MemoryJobRow, MemoryRegistrationRow


class PendingWindowReading:
    """按封存顺序列出截至当前任务尚未被覆盖的同目标窗口。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次查询使用的数据库会话。

        Args:
            session: 由仓储管理的只读会话或发布事务会话。
        """
        self._session = session

    async def run(self, job_id: str, job_type: MemoryTaskKind, chain: MemoryChain) -> tuple[str, ...]:
        """读取同角色、同目标键、同范围下截至当前任务的未完成窗口。

        Args:
            job_id: 当前任务标识。
            job_type: 任务类型（日记、事件或画像）。
            chain: 对应的登记链，用于读取封存顺序。

        Returns:
            按封存顺序排列的窗口标识，最后一项为当前窗口。

        Raises:
            StoredPayloadError: 当前任务不存在或已经被标记覆盖。
        """
        job, registration = MemoryJobRow, MemoryRegistrationRow
        current = aliased(MemoryJobRow)
        rows = await self._session.execute(
            select(job.job_id, job.window_id)
            .join(current, and_(
                current.job_id == job_id,
                current.job_type == job.job_type,
                current.character_id == job.character_id,
                current.target_key == job.target_key,
                current.scope == job.scope,
            ))
            .outerjoin(registration, and_(
                registration.window_id == job.window_id,
                registration.chain == chain,
            ))
            .where(
                job.job_type == job_type,
                job.completed_by.is_(None),
                # 早期单窗画像没有完成标记，已成功的窗口不能再次作为补偿材料。
                job.state != Phase.DONE,
            )
            .order_by(
                func.coalesce(registration.sealed_at, job.created_at),
                job.window_id, job.created_at, job.job_id,
            )
        )
        windows = []
        for source_job_id, window_id in rows:
            windows.append(window_id)
            if source_job_id == job_id:
                return tuple(windows)
        raise StoredPayloadError("当前任务不在待处理窗口中")
