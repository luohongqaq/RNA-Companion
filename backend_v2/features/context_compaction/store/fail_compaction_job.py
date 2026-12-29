"""摘要执行失败时的收尾：排进重试，或者转成终态。

执行器通过仓储报告生成失败。脚本核对领取代次并更新任务状态，
事务由仓储提交，后续重试由后台调度。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, JobFailure, Phase

from ..domain.job import AUTO_COMPACTION_RETRY, MANUAL_COMPACTION_RETRY, next_state
from .orm_models import CompactionJobRow


class CompactionJobFailure:
    """执行失败时收尾，永久失败直接结束任务。

    换窗后记忆任务仍可读取前驱摘要。暂时失败只按累计失败次数决定是否重试，
    领取代次仅用于阻止旧执行者写回。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """绑定当前事务会话。"""
        self._session = session

    async def run(
        self, job_id: str, retry_count: int, failure: JobFailure, now: datetime,
    ) -> bool | None:
        """收尾一次失败。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的代次。
            failure: 本次失败的分类和诊断信息。
            now: 失败时间。

        Returns:
            是否还会重试，领取代次失效时返回 None，避免误通知封存失败。
        """

        job = await self._session.scalar(
            select(CompactionJobRow).where(CompactionJobRow.job_id == job_id)
        )
        if job is None or not job.is_running_attempt(retry_count):
            return None

        job.failure_json = failure.to_json()
        job.failure_count += 1
        job.updated_at = now
        # 用尽重试次数只改变任务终态，保留本次异常的真实分类。
        policy = MANUAL_COMPACTION_RETRY if job.seal_request_id is not None else AUTO_COMPACTION_RETRY
        give_up = failure.is_permanent or not policy.should_retry(job.failure_count)
        event = JobEvent.PERMANENT if give_up else JobEvent.FAILED
        job.state = next_state(job.state, event)
        if job.state != Phase.FAILED.value:
            job.available_at = now + policy.retry_delay(job.failure_count)
            job.lease_until = None
            return True

        job.lease_until = None
        job.finished_at = now
        return False
