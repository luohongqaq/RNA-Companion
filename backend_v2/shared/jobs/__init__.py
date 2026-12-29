"""任务的公共形状：派发器和任务族交换的值、状态转移表、租约与退避。

这里只有值和纯机制。队列、并发槽这些机制在 `infrastructure/jobs/`，
任务族自己的阶段和转移表在各自的模块里。
"""

from .domain.failure import FailureType, JobFailure
from .domain.fsm import (
    LIVE_JOB_STATES, JobEvent, Phase, TransitionTable,
)
from .lease import (
    BACKGROUND_LEASE, REPLY_LEASE, Lease,
)
from .domain.retry_policy import RetryPolicy
from .domain.candidate import JobCandidate
from .ports import Job, JobExecutor, JobSource

# 通过 Task.cancel(msg) 传递停机原因，避免与用户取消或输入作废混淆。
JOB_RUNNER_STOPPED = "job_runner_stopped"

__all__ = [
    "JOB_RUNNER_STOPPED",
    "BACKGROUND_LEASE",
    "FailureType",
    "Job",
    "JobCandidate",
    "JobEvent",
    "JobExecutor",
    "JobFailure",
    "JobSource",
    "LIVE_JOB_STATES",
    "Lease",
    "Phase",
    "REPLY_LEASE",
    "RetryPolicy",
    "TransitionTable",
]
