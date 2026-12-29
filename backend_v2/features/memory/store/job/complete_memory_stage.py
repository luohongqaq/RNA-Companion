"""保存本阶段产物并推进到下一阶段。

执行器在模型调用和校验都成功后调用。阶段与运行态由转移表决定：最后一段
成功即任务完成，其余阶段留在运行中直接进入下一段。完整替换业务进度，
用量数组不会被覆盖。各类任务的专用写入和阶段推进共用同一个写事务。
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import StoredPayloadError
from shared.jobs import Phase

from ...domain.event.progress import EventJobProgress
from ...domain.job import MemoryTaskKind, StageCommitResult, memory_task_state_machine
from ...domain.job_progress import MemoryJobProgress
from ...domain.topic.progress import TopicJobProgress
from .job_rules_registry import build_job_rules
from ..orm_models import MemoryJobRow


class MemoryStageCompletion:
    """推进一条正在执行的任务。

    Args:
        session: 已开启的写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入保存阶段产物和推进状态的事务。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session
        self._job_rules = build_job_rules(session)

    async def run(
        self, job_id: str, attempt: int, progress: MemoryJobProgress, now: datetime,
    ) -> StageCommitResult:
        """保存阶段数据并查表推进。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。
            progress: 本阶段完成后的完整业务进度。
            now: 完成时间。

        Returns:
            提交成功、领取失效或来源变化。来源变化时任务已重新待领。
        """

        # 先核对运行状态和领取代次，防止旧执行器覆盖接手者的进度。
        row = await self._session.get(MemoryJobRow, job_id)
        if row is None or not row.is_running_attempt(attempt):
            return StageCommitResult.LEASE_LOST

        kind = MemoryTaskKind(row.job_type)
        # 索引和激活只能沿用已经领号的候选，不能替换正文或自行指定版本。
        if isinstance(progress, (EventJobProgress, TopicJobProgress)):
            if row.stage in ("index", "activate"):
                saved = kind.restore_progress(row.result_json)
                if saved != progress or set(progress.candidate_ids()) != set(progress.candidate_revisions):
                    raise StoredPayloadError("索引候选与已保存的版本不一致")
            elif progress.candidate_revisions:
                raise StoredPayloadError("候选只能在索引阶段领号")
        job_rules = self._job_rules[kind]
        # 来源变化时，任务规则已重置进度，不能再写入本次产物。
        if not await job_rules.commit_stage(row, progress, now):
            return StageCommitResult.SOURCE_CHANGED

        # 本阶段成功后，查转移表确定下一阶段和运行状态。
        stage, phase = memory_task_state_machine.after_stage(kind, row.stage, progress)

        # 在同一事务中保存进度并推进阶段，保留模型调用期间追加的用量。
        row.result_json = kind.store_progress(progress, row.result_json)
        row.stage = stage
        row.state = phase.value
        row.updated_at = now

        # 最后一段完成才释放租约，中间阶段由本次领取的执行器接着跑。
        if phase is Phase.DONE:
            row.finished_at = now
            row.lease_until = None
        await self._session.flush()
        return StageCommitResult.COMMITTED
