"""任务执行机制：派发循环与并发额度。

派发器与任务族交换的值和接口在 `shared/jobs`；这里只有队列、协程和信号量这些机制。
"""

from .pool import JobPool
from .runner import JobResources, JobRunner

__all__ = ["JobPool", "JobResources", "JobRunner"]
