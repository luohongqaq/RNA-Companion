"""压缩任务与摘要快照的持久化端口。

摘要执行器按领取代次提交生成产物，窗口交接使用公开的压缩状态。
领取记录和快照由压缩模块内部使用，数据库事务由具体仓储实现管理。
"""

from abc import ABC, abstractmethod

from contracts.context_compaction import CompactionState
from shared.jobs import JobCandidate, JobFailure

from .domain.job import ClaimedCompactionJob
from .domain.summary import GeneratedSummary, SummarySnapshot


class CompactionStore(ABC):
    """压缩任务与摘要快照的持久化端口。

    时间戳和租约由实现自己盖：调用方只传业务参数，这样这些方法可以直接当派发器
    和交接服务的回调使用。
    """

    @abstractmethod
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

    @abstractmethod
    async def resume_manual_compaction(self, window_id: str, through_turn_seq: int, request_id: str) -> bool:
        """启动时找回匹配的未完成摘要任务，为旧任务补齐封存请求标识。

        Args:
            window_id: 待封存窗口。
            through_turn_seq: 封存要求的冻结点。
            request_id: 待恢复的封存请求标识。

        Returns:
            是否找到可继续等待的摘要任务。
        """

    @abstractmethod
    async def cancel_compaction_jobs(self, window_id: str, seal_request_id: str) -> int:
        """把这个窗口上还没跑完的摘要任务作废。

        Args:
            window_id: 窗口标识。
            seal_request_id: 仅取消该请求登记的任务。

        Returns:
            作废了几条。
        """

    @abstractmethod
    async def scan_compaction_jobs(self, limit: int) -> list[JobCandidate]:
        """列出可以领取的摘要任务。

        Args:
            limit: 最多返回几条。

        Returns:
            候选任务及其来源窗口标识。
        """

    @abstractmethod
    async def claim_compaction_job(self, job_id: str) -> ClaimedCompactionJob | None:
        """领取一条摘要任务，并给它盖上租约。

        Args:
            job_id: 任务标识。

        Returns:
            执行器需要的字段；领不到时返回 None。
        """

    @abstractmethod
    async def renew_compaction_lease(self, job_id: str, retry_count: int) -> bool:
        """给正在生成的摘要任务续租。

        模型调用比租约长，执行器在等它的时候按心跳续租。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的代次。

        Returns:
            还在这次领取名下时为 True。
        """

    @abstractmethod
    async def reset_expired_compaction_jobs(self) -> int:
        """把租约过期的摘要任务收回待领。

        Returns:
            收回了多少条。
        """

    @abstractmethod
    async def reset_interrupted_compaction_jobs(self) -> int:
        """把上次进程停下时还在执行的摘要任务收回待领。

        收回时保留已累计的失败次数，不消耗新的重试机会；等待退避的任务保留原定时间。

        Returns:
            收回了多少条。
        """

    @abstractmethod
    async def publish_summary(self, job_id: str, retry_count: int, summary: GeneratedSummary) -> bool:
        """把生成好的摘要写成快照。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的代次。
            summary: 摘要生成服务返回的渲染文本、结构化内容和哈希。

        Returns:
            是否写下；任务已经被别人接手时返回 False。
        """

    @abstractmethod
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

    @abstractmethod
    async def read_summary_snapshot(self, window_id: str) -> SummarySnapshot | None:
        """读一个窗口最新一份摘要。

        Args:
            window_id: 窗口标识。

        Returns:
            最新的摘要；还没有时为 None。
        """

    @abstractmethod
    async def read_inherited_snapshot(self, predecessor_id: str) -> SummarySnapshot | None:
        """读前驱窗口的摘要，供后继窗口的回复使用。"""

    @abstractmethod
    async def read_snapshot(self, snapshot_id: str) -> SummarySnapshot | None:
        """按标识读一份快照，不过滤发布状态。

        Args:
            snapshot_id: 快照标识。

        Returns:
            快照；不存在时为 None。
        """

    @abstractmethod
    async def manual_compaction_failed(
        self, window_id: str, through_turn_seq: int, request_id: str,
    ) -> bool:
        """检查指定窗口和冻结点上属于本次封存请求的任务是否已终态失败。"""

    @abstractmethod
    async def read_compaction_state(self, window_id: str) -> CompactionState:
        """读一个窗口的摘要状态。

        Args:
            window_id: 窗口标识。

        Returns:
            能切时是覆盖到的轮次，以及 ready / failed / pending。
        """
