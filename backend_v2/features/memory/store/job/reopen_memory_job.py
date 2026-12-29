"""把一条失败的任务重新开放。

只有 failed 允许重开：保留原任务标识、阶段、固定输入和已保存的阶段数据，
清租约、重置失败次数并立即可领；领取代次不回退，旧的执行者仍然写不进来。
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, Phase

from ...domain.job import memory_task_state_machine
from ..orm_models import MemoryJobRow


class MemoryJobReopening:
    """重开一条失败的任务。

    Args:
        session: 已开启的写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入重开失败任务的事务。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def run(self, job_id: str, reason: str, now: datetime) -> bool:
        """重开任务。

        Args:
            job_id: 任务标识。
            reason: 重开原因，写进任务行供排查。
            now: 重开时间。

        Returns:
            是否重开；状态不允许或任务不存在时为 False。
        """

        row = await self._session.get(MemoryJobRow, job_id)
        if row is None or row.state != Phase.FAILED or row.completed_by is not None:
            return False

        _, phase = memory_task_state_machine.next_state(
            row.job_type, row.stage, row.state, JobEvent.REOPENED,
        )
        row.state = phase.value
        # 人工重开给当前阶段新的纠错预算，避免反复重放三次已耗尽的错误输出。
        if row.result_json and "llm_call_progress" in row.result_json:
            row.result_json = {key: value for key, value in row.result_json.items() if key != "llm_call_progress"}
        row.failure_count = 0
        row.available_at = now
        row.lease_until = None
        row.reopened_reason = reason
        row.reopened_at = now
        row.finished_at = None
        row.updated_at = now
        await self._session.flush()
        return True
