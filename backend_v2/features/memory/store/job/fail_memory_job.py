"""收尾一次记忆任务失败：排进重试，或用完次数转终态。

仓储复核领取代次后，在同一事务内保存失败诊断、释放租约并推进状态。
暂时失败按原有规则退避，耗尽预算时仍保留原始失败分类。
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, JobFailure, Phase

from ...domain.job import LLM_OUTPUT_ATTEMPTS_EXHAUSTED, MEMORY_RETRY, memory_task_state_machine
from ..orm_models import MemoryJobRow


class MemoryJobFailure:
    """执行失败时收尾，不把任务留给租约去兜。

    Args:
        session: 已开启的写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入记录失败与下次可领取时间的事务。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def run(
        self, job_id: str, attempt: int, failure: JobFailure, now: datetime,
    ) -> bool:
        """收尾一次失败。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。
            failure: 失败类型及可落库的诊断信息。
            now: 失败时间。

        Returns:
            是否还会重试。
        """

        row = await self._session.get(MemoryJobRow, job_id)
        if row is None or not row.is_running_attempt(attempt):
            return False

        row.failure_json = failure.to_json()
        row.failure_count += 1
        row.updated_at = now
        # 已耗尽即时纠错次数的输出不能再排队，仍保留暂时失败分类和人工重开能力。
        give_up = (
            failure.is_permanent or failure.error == LLM_OUTPUT_ATTEMPTS_EXHAUSTED
            or not MEMORY_RETRY.should_retry(row.failure_count)
        )
        event = JobEvent.PERMANENT if give_up else JobEvent.FAILED
        _, phase = memory_task_state_machine.next_state(row.job_type, row.stage, row.state, event)
        row.state = phase.value
        row.lease_until = None
        if phase is Phase.FAILED:
            row.finished_at = now
            await self._session.flush()
            return False

        # 保留当前阶段和已提交的产物，退避期结束后从这一阶段再试。
        row.available_at = now + MEMORY_RETRY.retry_delay(row.failure_count)
        await self._session.flush()
        return True
