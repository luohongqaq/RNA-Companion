"""记录一次记忆任务执行中的调用次数。

任务快照随阶段提交而替换，计数只在本次领取内有效。
"""

from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .job import ClaimedMemoryJob
from .llm_progress import LlmSample


@dataclass
class MemoryJobExecutionContext:
    """一次领取的运行时状态，由执行器创建并在各阶段之间传递。

    job 是当前阶段的不可变快照。执行器提交阶段后替换快照，调用次数只在
    本次执行中累积，任务重新领取时自然重置。

    Attributes:
        job: 当前阶段正在执行的任务快照。
        save_feedback: 可选的模型反馈持久化回调，用于记录纠错样本。
    """

    job: ClaimedMemoryJob
    save_feedback: Callable[[str, int, LlmSample], Awaitable[bool]] | None = None
    _calls: Counter[str] = field(default_factory=Counter, init=False)

    def next_call_seq(self) -> int:
        """分配当前阶段的模型调用序号。

        Returns:
            从 1 开始的序号，重复进入同一阶段时继续递增。
        """
        stage = self.job.stage
        self._calls[stage] += 1
        return self._calls[stage]
