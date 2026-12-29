"""领取摘要任务，读冻结原文，生成摘要并写回快照。

执行器通过容器注入的查询方法读取窗口，不访问对话表。压缩服务生成摘要，
任务仓储负责发布快照，提交后再通知窗口交接。模型调用期间按心跳续租：
租约只覆盖两次心跳之间，不覆盖整次调用。
"""

import logging
import time
from collections.abc import Awaitable, Callable

from shared.jobs import BACKGROUND_LEASE, JobCandidate, JobExecutor, JobFailure, JobSource

from contracts.conversation import WindowSource

from .domain.job import ClaimedCompactionJob
from .domain.summary import GeneratedSummary


logger = logging.getLogger("rna_companion.compaction")

# 冻结原文和前驱材料由对话模块提供；压缩模块读不到对话的表。
LoadSource = Callable[[str, int], Awaitable[WindowSource]]
# 窗口归属也由对话模块提供，派发按对话串行。
LoadConversationIds = Callable[[tuple[str, ...]], Awaitable[dict[str, str]]]
ScanCompactionJobs = Callable[[int], Awaitable[list[JobCandidate]]]
ClaimCompactionJob = Callable[[str], Awaitable[ClaimedCompactionJob | None]]
ResetExpiredJobs = Callable[[], Awaitable[int]]
CompactContext = Callable[[WindowSource], Awaitable[GeneratedSummary]]
PublishSummary = Callable[[str, int, GeneratedSummary], Awaitable[bool]]
FailCompactionJob = Callable[[str, int, JobFailure], Awaitable[bool | None]]
RenewCompactionLease = Callable[[str, int], Awaitable[bool]]


class CompactionJobSource(JobSource[ClaimedCompactionJob]):
    """扫描任务表，把来源窗口换成派发用的对话标识。"""

    def __init__(
        self, load_conversation_ids: LoadConversationIds,
        scan_jobs: ScanCompactionJobs, claim_job: ClaimCompactionJob,
        reset_expired: ResetExpiredJobs | None = None,
    ) -> None:
        """接入窗口归属查询和任务表的扫描、领取方法。

        Args:
            load_conversation_ids: 按窗口批量取对话标识的方法。
            scan_jobs: 列出待办的方法。
            claim_job: 领取一条待办的方法。
            reset_expired: 回收过期租约的方法；每次扫描前先跑一次。
        """
        self._load_conversation_ids = load_conversation_ids
        self._scan_jobs = scan_jobs
        self._claim_job = claim_job
        self._reset_expired = reset_expired

    async def scan(self, limit: int) -> list[JobCandidate]:
        """先回收过期租约，再把来源窗口换成派发用的对话标识。"""
        if self._reset_expired is not None:
            await self._reset_expired()
        candidates = await self._scan_jobs(limit)
        if not candidates:
            return []
        # 任务表只记窗口标识；窗口归属由对话模块一次查齐。
        window_ids = tuple(candidate.serial_key for candidate in candidates)
        conversation_ids = await self._load_conversation_ids(window_ids)
        return [
            JobCandidate(candidate.job_id, conversation_ids[candidate.serial_key])
            for candidate in candidates if candidate.serial_key in conversation_ids
        ]

    async def claim(self, candidate: JobCandidate) -> ClaimedCompactionJob | None:
        """为候选任务领取一次有期限的租约。"""
        return await self._claim_job(candidate.job_id)


class CompactionJobExecutor(JobExecutor[ClaimedCompactionJob]):
    """读取冻结的对话，生成摘要并保存快照。"""

    def __init__(
        self, load_source: LoadSource, compact: CompactContext,
        publish_summary: PublishSummary, fail_job: FailCompactionJob,
        renew_lease: RenewCompactionLease,
        on_compaction_published: Callable[[str], Awaitable[None]] | None = None,
        on_manual_failure: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        """接入冻结原文、生成方法和任务表的写回方法。

        Args:
            load_source: 按窗口和冻结点读取原文与继承材料的方法。
            compact: 接收原文和继承材料的摘要生成方法。
            publish_summary: 保存快照并结束任务的方法。
            fail_job: 保存失败并决定是否重试的方法。
            renew_lease: 按任务和代次续租的方法，模型调用期间定时调用。
            on_manual_failure: 手动摘要终止时按请求标识解除封存等待。
            on_compaction_published: 快照写好后检查一次交接；不接时只等下一轮采用。
        """
        self._load_source = load_source
        self._compact = compact
        self._publish_summary = publish_summary
        self._fail_job = fail_job
        self._renew_lease = renew_lease
        self._on_manual_failure = on_manual_failure
        self._on_compaction_published = on_compaction_published

    async def execute(self, job: ClaimedCompactionJob) -> None:
        """执行已领取的任务，并使用领取代次保护写回。"""
        job_id, retry_count = job.job_id, job.retry_count
        started_at = time.monotonic()
        logger.info(
            "compaction.job_started job_id=%s window_id=%s through_turn_seq=%s attempt=%s",
            job_id, job.window_id, job.through_turn_seq, retry_count,
        )
        try:
            stage = "load_source"
            stage_started_at = time.monotonic()
            # 领取时已经确定冻结点，摘要只读取这个范围内的完整回合。
            source = await self._load_source(job.window_id, job.through_turn_seq)
            logger.info(
                "compaction.source_loaded job_id=%s turns=%s inherited_turns=%s duration_ms=%.0f",
                job_id,
                len(source.turns),
                len(source.inherited.complete_turns) if source.inherited is not None else 0,
                (time.monotonic() - stage_started_at) * 1000,
            )
            stage = "summarize"
            summary = await BACKGROUND_LEASE.run_under(
                self._compact(source),
                lambda: self.renew_lease(job),
                name=f"compaction.summarize.{job_id}",
            )
            if summary is None:
                # 租约已经被别人接手：这次生成的摘要不能发布，留给新执行者重做。
                logger.warning("compaction.lease_lost job_id=%s", job_id)
                return
            stage = "publish"
            published = await self._publish_summary(job_id, retry_count, summary)
            logger.info(
                "compaction.published job_id=%s window_id=%s persisted=%s total_duration_ms=%.0f",
                job_id, job.window_id, published, (time.monotonic() - started_at) * 1000,
            )
            if published and self._on_compaction_published is not None:
                # 摘要刚就绪时窗口可能已经在硬线上等它。
                await self._on_compaction_published(job.window_id)
        except Exception as exc:
            failure = JobFailure.from_execution_error(
                exc, kind="compaction", stage=stage, attempt=retry_count,
            )
            retrying = await self._fail_job(job_id, retry_count, failure)
            # 只有本次领取确实提交了终态，才能通知原封存请求。失租时返回 None。
            if retrying is False and job.seal_request_id is not None and self._on_manual_failure is not None:
                await self._on_manual_failure(job.seal_request_id)
            raise

    async def renew_lease(self, job: ClaimedCompactionJob) -> bool:
        """续一次租，确认这条任务还在自己手里。

        数据库抖动按"还在自己手里"处理：一次瞬断不该把跑了很久的模型调用取消掉。
        真被收回时，发布那一步会因为代次对不上而落空，不会写脏数据。

        Args:
            job: 领取到的任务。

        Returns:
            任务是否还在自己手里。
        """
        try:
            return await self._renew_lease(job.job_id, job.retry_count)
        except Exception:
            logger.exception("compaction.renew_failed job_id=%s", job.job_id)
            return True
