"""压缩任务领到的值和阶段转移表。

仓储领取后将冻结点和领取代次交给执行器。发布和失败处理按代次核对任务，
状态转移由本文件的转移表约束，写入由仓储事务负责。
"""

from dataclasses import dataclass

from shared.jobs import JobEvent, Phase, RetryPolicy, TransitionTable


@dataclass(frozen=True)
class ClaimedCompactionJob:
    """领取到的一条摘要任务。

    冻结点在登记时就固定了：摘要只覆盖第 1 到 `through_turn_seq` 轮，
    之后新增的轮次由交接事务当尾部带走，不会再进这份摘要。

    Attributes:
        job_id: 任务标识。
        window_id: 所属窗口。
        through_turn_seq: 冻结点。
        retry_count: 领取时的代次，每次领取 +1。
        seal_request_id: 手动封存请求标识，自动摘要为空。
    """

    job_id: str
    window_id: str
    through_turn_seq: int
    retry_count: int
    seal_request_id: str | None = None


SUMMARIZE = "summarize"
# 自动摘要可等待服务恢复，手动封存期间用户无法发消息，采用较短的时间表。
AUTO_COMPACTION_RETRY = RetryPolicy(delays=(2, 5, 15, 60, 300, 900, 3600, 10800))
MANUAL_COMPACTION_RETRY = RetryPolicy(delays=(2, 5, 15))

COMPACTION_TRANSITIONS = TransitionTable({
    (SUMMARIZE, Phase.READY, JobEvent.CLAIMED): (SUMMARIZE, Phase.RUNNING),
    (SUMMARIZE, Phase.RUNNING, JobEvent.DONE): (SUMMARIZE, Phase.DONE),
    (SUMMARIZE, Phase.RUNNING, JobEvent.FAILED): (SUMMARIZE, Phase.READY),
    (SUMMARIZE, Phase.RUNNING, JobEvent.PERMANENT): (SUMMARIZE, Phase.FAILED),
    (SUMMARIZE, Phase.RUNNING, JobEvent.EXPIRED): (SUMMARIZE, Phase.READY),
    (SUMMARIZE, Phase.READY, JobEvent.SUPERSEDED): (SUMMARIZE, Phase.OBSOLETE),
    (SUMMARIZE, Phase.RUNNING, JobEvent.SUPERSEDED): (SUMMARIZE, Phase.OBSOLETE),
    (SUMMARIZE, Phase.OBSOLETE, JobEvent.REOPENED): (SUMMARIZE, Phase.READY),
    (SUMMARIZE, Phase.FAILED, JobEvent.REOPENED): (SUMMARIZE, Phase.READY),
})


def next_state(phase: str | Phase, event: str | JobEvent) -> str:
    """返回压缩任务发生这件事之后的运行态。

    Args:
        phase: 当前运行态。
        event: 执行器观察到的事件。

    Returns:
        下一个运行态的值。
    """
    return COMPACTION_TRANSITIONS.next(SUMMARIZE, phase, event)[1].value
