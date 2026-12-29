"""通过事件任务覆盖和增量来源判定单窗主题是否完成。

同一批补提可能覆盖多个窗口。只检查引用当前窗口的增量，避免把同批其他
窗口的工作算进来。查询不创建额外的完成标记。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...domain.event.delta import EventSettlementState
from ...domain.job import MemoryTaskKind
from ..orm_models import MemoryEventDeltaRow, MemoryJobRow


class WindowTopicCompletionReading:
    """读取指定窗口在主题链上的完成情况。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定仓储提供的读会话。

        Args:
            session: 当前数据库会话。
        """
        self._session = session

    async def run(self, window_id: str) -> bool:
        """先核对跨日覆盖，再检查对应发布任务产生的未结算增量。

        Args:
            window_id: 需要核对的来源窗口。

        Returns:
            所有日期均完成且没有属于该窗口的待处理增量时返回 True。
        """
        job = MemoryJobRow
        publishers = set(await self._session.scalars(select(job.completed_by).where(
            job.job_type == MemoryTaskKind.EXTRACT_EVENTS, job.window_id == window_id,
        )))
        if not publishers or None in publishers:
            return False
        return not await self.pending_delta_ids(window_id, publishers)

    async def pending_delta_ids(self, window_id: str, publishers: set[str]) -> set[str]:
        """从实际发布任务中筛出本窗贡献的未结算增量。

        Args:
            window_id: 需要检查的来源窗口。
            publishers: 覆盖本窗各日期的事件任务，可能包含后窗补写任务。

        Returns:
            首个来源或补充来源包含本窗的增量标识。
        """
        delta = MemoryEventDeltaRow
        pending = await self._session.execute(select(delta.delta_id, delta.source_window_id, delta.changes_json).where(
            delta.source_job_id.in_(publishers), delta.settlement_state == EventSettlementState.PENDING,
        ))
        return {key for key, first, changes in pending
                if first == window_id or window_id in changes.get("source_window_ids", ())}
