"""为压缩任务和摘要快照开启 SQLite 会话及事务。

服务与后台任务通过这里读取压缩状态、领取任务和发布摘要。脚本复用仓储会话，
发布时快照与任务状态一起提交，通知交接服务由执行器负责。
"""

from sqlalchemy.exc import IntegrityError

from infrastructure.sqlite import SQLiteDatabase
from contracts.context_compaction import CompactionState
from shared.jobs import BACKGROUND_LEASE, JobCandidate, JobFailure
from shared.time import BackendTime

from .compaction_store import CompactionStore
from .domain.job import ClaimedCompactionJob
from .domain.summary import GeneratedSummary, SummarySnapshot
from .store.claim_compaction_job import CompactionJobClaiming
from .store.fail_compaction_job import CompactionJobFailure
from .store.publish_summary import SummaryPublishing
from .store.read_summary_snapshot import SummarySnapshotReading
from .store.read_compaction_state import CompactionStateReading
from .store.register_compaction_job import CompactionJobRegistration
from .store.renew_compaction_lease import CompactionLeaseRenewal
from .store.reset_compaction_jobs import CompactionJobResetting
from .store.scan_compaction_jobs import CompactionJobScanning


class SQLiteCompactionStore(CompactionStore):
    """为压缩任务和摘要快照开启 SQLite 会话及事务。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        """绑定已经打开的业务库。

        Args:
            database: 应用启动时打开的 SQLite。
        """
        self._database = database

    async def register_compaction_job(
        self, window_id: str, through_turn_seq: int, *, seal_request_id: str | None = None,
    ) -> str | None:
        """给一个窗口登记摘要任务。

        Args:
            window_id: 窗口标识。
            through_turn_seq: 冻结点，第 1 到这一轮进摘要。
            seal_request_id: 手动封存请求标识。传入时先作废这个窗口上没跑完的自动任务，再登记整窗的。

        Returns:
            新任务标识；已经有没跑完的任务或同一冻结点已经做完时返回 None。
        """
        try:
            async with self._database.transaction() as session:
                return await CompactionJobRegistration(session).run(
                    window_id, through_turn_seq, BackendTime.now(), seal_request_id=seal_request_id,
                )
        except IntegrityError:
            # 两个执行者同时越过 80%：唯一索引挡下第二个，结果和"已有任务"一样。
            return None

    async def resume_manual_compaction(self, window_id: str, through_turn_seq: int, request_id: str) -> bool:
        """启动时找回匹配的未完成摘要任务，为旧任务补齐封存请求标识。

        Args:
            window_id: 待封存窗口。
            through_turn_seq: 封存要求的冻结点。
            request_id: 待恢复的封存请求标识。

        Returns:
            是否找到可继续等待的摘要任务。
        """
        async with self._database.transaction() as session:
            return await CompactionJobRegistration(session).resume(window_id, through_turn_seq, request_id)

    async def cancel_compaction_jobs(self, window_id: str, seal_request_id: str) -> int:
        """把这个窗口上还没跑完的摘要任务作废。

        Args:
            window_id: 窗口标识。
            seal_request_id: 仅取消该请求登记的任务。

        Returns:
            作废了几条。
        """
        async with self._database.transaction() as session:
            return await CompactionJobResetting(session).obsolete_live(window_id, seal_request_id, BackendTime.now())

    async def scan_compaction_jobs(self, limit: int) -> list[JobCandidate]:
        """列出可以领取的摘要任务。

        Args:
            limit: 最多返回几条。

        Returns:
            候选任务及其来源窗口标识。
        """
        async with self._database.db_session() as session:
            return await CompactionJobScanning(session).run(BackendTime.now(), limit)

    async def claim_compaction_job(self, job_id: str) -> ClaimedCompactionJob | None:
        """领取一条摘要任务，并给它盖上租约。

        Args:
            job_id: 任务标识。

        Returns:
            执行器需要的字段；领不到时返回 None。
        """
        now = BackendTime.now()
        async with self._database.transaction() as session:
            return await CompactionJobClaiming(session).run(
                job_id, now, BACKGROUND_LEASE.deadline(now),
            )

    async def renew_compaction_lease(self, job_id: str, retry_count: int) -> bool:
        """给正在生成的摘要任务续租。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的代次。

        Returns:
            还在这次领取名下时为 True。
        """
        now = BackendTime.now()
        async with self._database.transaction() as session:
            return await CompactionLeaseRenewal(session).run(
                job_id, retry_count, now, BACKGROUND_LEASE.deadline(now),
            )

    async def reset_expired_compaction_jobs(self) -> int:
        """把租约过期的摘要任务收回待领。

        Returns:
            收回了多少条。
        """
        async with self._database.transaction() as session:
            return await CompactionJobResetting(session).run(BackendTime.now())

    async def reset_interrupted_compaction_jobs(self) -> int:
        """把上次进程停下时还在执行的摘要任务收回待领。

        收回时保留已累计的失败次数，不消耗新的重试机会；等待退避的任务保留原定时间。

        Returns:
            收回了多少条。
        """
        async with self._database.transaction() as session:
            return await CompactionJobResetting(session).interrupted(BackendTime.now())

    async def publish_summary(self, job_id: str, retry_count: int, summary: GeneratedSummary) -> bool:
        """把生成好的摘要写成快照。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的代次。
            summary: 摘要生成服务返回的渲染文本、结构化内容和哈希。

        Returns:
            是否写下；任务已经被别人接手时返回 False。
        """
        async with self._database.transaction() as session:
            return await SummaryPublishing(session).run(
                job_id, retry_count, summary.summary_text, summary.summary_json,
                summary.content_hash, BackendTime.now(),
            )

    async def fail_compaction_job(
        self, job_id: str, retry_count: int, failure: JobFailure,
    ) -> bool | None:
        """收尾一次摘要失败。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的代次。
            failure: 本次失败的分类和诊断信息。

        Returns:
            是否还会重试，领取代次失效时返回 None。
        """
        async with self._database.transaction() as session:
            return await CompactionJobFailure(session).run(
                job_id, retry_count, failure, BackendTime.now(),
            )

    async def read_summary_snapshot(self, window_id: str) -> SummarySnapshot | None:
        """读一个窗口最新一份摘要。

        Args:
            window_id: 窗口标识。

        Returns:
            最新的摘要；还没有时为 None。
        """
        async with self._database.db_session() as session:
            return await SummarySnapshotReading(session).read_latest_ready_snapshot(window_id)

    async def read_inherited_snapshot(self, predecessor_id: str) -> SummarySnapshot | None:
        """读前驱窗口的摘要，供后继窗口的回复使用。

        Args:
            predecessor_id: 前驱窗口标识。

        Returns:
            前驱最新的摘要；还没有时为 None。
        """
        async with self._database.db_session() as session:
            return await SummarySnapshotReading(session).read_latest_published_snapshot(predecessor_id)

    async def read_snapshot(self, snapshot_id: str) -> SummarySnapshot | None:
        """按标识读一份快照，不过滤发布状态。

        Args:
            snapshot_id: 快照标识。

        Returns:
            快照；不存在时为 None。
        """
        async with self._database.db_session() as session:
            return await SummarySnapshotReading(session).read_snapshot_by_id(snapshot_id)

    async def manual_compaction_failed(
        self, window_id: str, through_turn_seq: int, request_id: str,
    ) -> bool:
        """在独立读会话中核对本次封存的摘要任务是否已终态失败。"""
        async with self._database.db_session() as session:
            return await CompactionStateReading(session).manual_failed(window_id, through_turn_seq, request_id)

    async def read_compaction_state(self, window_id: str) -> CompactionState:
        """读一个窗口的摘要状态。

        Args:
            window_id: 窗口标识。

        Returns:
            能切时是覆盖到的轮次，以及 ready / failed / pending。
        """
        async with self._database.db_session() as session:
            return await CompactionStateReading(session).run(window_id)
