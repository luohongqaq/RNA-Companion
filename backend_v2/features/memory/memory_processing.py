"""领取记忆任务，并在租约下走完一条链。

派发器统一扫描和领取已启用的任务；阶段本身由各链交付时注入。这里统一负责阶段的
生命周期：执行期间按心跳续租，成功后保存本阶段产物并进入下一段，失败按记忆
自己的退避表重试，租约丢了就不再落任何结果。没有执行器的阶段不会被标成完成
——空实现标记成功会让后面的链以为这一窗已经处理过。
"""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import replace

from shared.jobs import (
    BACKGROUND_LEASE, JobCandidate, JobExecutor, JobFailure, JobSource, Phase,
)

from .domain.job import ClaimedMemoryJob, MemoryTaskKind, StageCommitResult, memory_task_state_machine
from .domain.execution import MemoryJobExecutionContext
from .production.base import MemoryGenerator, MemoryLeaseLost, MissingMemoryStage
from .memory_store import MemoryStore


logger = logging.getLogger("rna_companion.memory")


class MemoryJobSource(JobSource[ClaimedMemoryJob]):
    """扫描所有启用类型的待领任务，并原子领取一条。"""

    def __init__(self, store: MemoryStore, kinds: frozenset[MemoryTaskKind]) -> None:
        """与执行器共用仓储，限定本派发器扫描的任务类型。

        Args:
            store: 记忆任务与登记记录的仓储。
            kinds: 已启用的记忆任务类型集合。
        """
        self._store = store
        self._kinds = kinds

    async def scan(self, limit: int) -> list[JobCandidate]:
        """先回收过期租约，再列出所有启用类型的待领任务。

        Args:
            limit: 最多返回几条。

        Returns:
            候选任务；串行键由登记时给定，扫描不重算。
        """

        # 先回收过期租约，让中断的任务有机会进入本轮候选。
        await self._store.reset_expired_memory_jobs()
        return await self._store.scan_memory_jobs(self._kinds, limit)

    async def claim(self, candidate: JobCandidate) -> ClaimedMemoryJob | None:
        """为候选任务领取一次有期限的租约。

        Args:
            candidate: 队列里拿到的钥匙。

        Returns:
            执行需要的数据；被别人领走、还没到期或独占条件不满足时返回 None。
        """

        return await self._store.claim_memory_job(candidate.job_id, self._kinds)


class MemoryJobExecutor(JobExecutor[ClaimedMemoryJob]):
    """从头到尾推进一条记忆任务，每个阶段都查转移表。

    一次领取把一个阶段接一个阶段走完：阶段成功就留下产物、进入下一段，失败就
    退回本阶段等待重试，租约丢了立即收手。这样"阶段名"既是恢复点，也是重启后
    继续的位置。

    Args:
        store: 记忆任务仓储。
        generators: 任务类型到生成器的映射。
    """

    def __init__(
        self,
        store: MemoryStore,
        generators: Mapping[MemoryTaskKind, MemoryGenerator],
        *,
        wake_topic_polling: Callable[[], None] | None = None,
    ) -> None:
        """按任务类型选择生成器并通过仓储保存阶段进度。

        Args:
            store: 记忆任务与登记记录的仓储。
            generators: 任务类型到生成器的映射，多个类型可共用同一个生成器。
            wake_topic_polling: 正式提交成功后唤醒主题登记的回调。
        """
        self._store = store
        self._generators = generators
        self._wake_topic_polling = wake_topic_polling

    async def execute(self, job: ClaimedMemoryJob) -> None:
        """执行已领取的任务，直到整条链完成或某一段失败。

        Args:
            job: 领取到的任务。

        Raises:
            NotImplementedError: 这一阶段没有执行器；不写完成，也不写失败。
            Exception: 阶段执行失败；失败已经记在任务行上，再交给派发器记日志。
        """

        generator = self._generators[job.kind]
        job_context = MemoryJobExecutionContext(job, self._store.save_llm_feedback)
        job_started_at = time.monotonic()
        logger.info(
            "memory.job_started job_id=%s kind=%s stage=%s attempt=%s",
            job.job_id, job.kind.value, job.stage, job.attempt,
        )
        while True:
            job = job_context.job
            stage_started_at = time.monotonic()
            try:
                # 先提交候选号再调用外部索引。中断后重新领取仍会取得相同版本。
                if job.stage == "index":
                    reserved = await self._store.reserve_index_revisions(job.job_id, job.attempt)
                    if reserved is None:
                        raise MemoryLeaseLost
                    job_context.job = job = replace(job, progress=reserved)
                # 执行当前阶段时并行续租，模型调用期间不占用提交事务。
                next_progress = await BACKGROUND_LEASE.run_under(
                    generator.execute_stage(job_context),
                    lambda: self._renew_lease(job),
                    name=f"memory.stage.{job.job_id}",
                )
                if next_progress is None:
                    # 续租失败说明本次领取已失效，不能再提交这一阶段的结果。
                    logger.warning(
                        "memory.lease_lost job_id=%s kind=%s stage=%s",
                        job.job_id, job.kind.value, job.stage,
                    )
                    return
                # 提交时由仓储复核领取代次，确认成功后才能使用新进度。
                commit_result = await self._store.complete_memory_stage(
                    job.job_id, job.attempt, next_progress,
                )
            except MemoryLeaseLost:
                # 心跳间隔内也可能被收回，旧执行器不能替新代次记录失败。
                logger.warning("memory.lease_lost job_id=%s stage=%s", job.job_id, job.stage)
                return
            except MissingMemoryStage:
                # 装配缺失不消耗业务重试次数，也不能把未执行的阶段标为完成。
                raise
            except Exception as exc:
                await self._record_failure(job, exc)
                raise
            if commit_result is StageCommitResult.SOURCE_CHANGED:
                # 仓储已将任务重新排队，来源变化不消耗失败重试次数。
                logger.info(
                    "memory.source_changed job_id=%s kind=%s stage=%s",
                    job.job_id, job.kind.value, job.stage,
                )
                return
            if commit_result is not StageCommitResult.COMMITTED:
                logger.warning(
                    "memory.stage_lease_lost job_id=%s kind=%s stage=%s",
                    job.job_id, job.kind.value, job.stage,
                )
                return
            next_stage, phase = memory_task_state_machine.after_stage(job.kind, job.stage, next_progress)
            logger.info(
                "memory.stage_committed job_id=%s kind=%s stage=%s next_stage=%s phase=%s duration_ms=%.0f",
                job.job_id,
                job.kind.value,
                job.stage,
                next_stage,
                phase.value,
                (time.monotonic() - stage_started_at) * 1000,
            )
            if phase is Phase.DONE:
                logger.info(
                    "memory.job_completed job_id=%s kind=%s persisted=True total_duration_ms=%.0f",
                    job.job_id,
                    job.kind.value,
                    (time.monotonic() - job_started_at) * 1000,
                )
                # 只有最后一段提交成功才通知。丢失唤醒信号还有定时补扫。
                # 每个记忆任务成功提交最后一个阶段后，执行器都会询问自己的任务进度对象是否要通知topic任务
                if self._wake_topic_polling and next_progress.should_wake_topic_polling():
                    self._wake_topic_polling()
                return
            # 沿用当前领取代次，把刚提交的进度直接交给下一阶段。
            job_context.job = replace(job, stage=next_stage, progress=next_progress, llm_call_progress=None)

    async def _renew_lease(self, job: ClaimedMemoryJob) -> bool:
        """续一次租，确认这条任务还在自己手里。

        数据库抖动按"还在自己手里"处理：一次瞬断不该把跑了很久的模型调用取消掉。
        真被收回时，落库会因为代次对不上而失败，不会写脏数据。

        Args:
            job: 领取到的任务。

        Returns:
            任务是否还在自己手里。
        """

        try:
            return await self._store.renew_memory_lease(job.job_id, job.attempt)
        except Exception:
            # 数据库异常时暂时继续执行，最终提交仍要核对领取代次。
            logger.exception("memory.renew_failed job_id=%s", job.job_id)
            return True

    async def _record_failure(self, job: ClaimedMemoryJob, exc: Exception) -> None:
        """把这次失败记到任务行上，由仓储决定重试还是转终态。

        保存当前阶段和领取代次。模型输出错误及未知异常可能含原始材料，不直接写入异常正文。

        Args:
            job: 领取到的任务。
            exc: 阶段抛出的异常。
        """

        failure = JobFailure.from_execution_error(
            exc, kind=job.kind.value, stage=job.stage, attempt=job.attempt,
        )
        try:
            await self._store.fail_memory_job(job.job_id, job.attempt, failure)
        except Exception:
            # 失败已经发生；记账失败只记日志，别盖掉真正的错误。
            logger.exception("memory.failure_record_failed job_id=%s", job.job_id)
