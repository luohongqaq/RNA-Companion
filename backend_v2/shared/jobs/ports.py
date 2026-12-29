"""派发机制的两个端口和它们交换的值：队列里放什么、从哪领、领到怎么干。"""

from abc import ABC, abstractmethod
from typing import Generic, TypeVar

from .domain.candidate import JobCandidate


Job = TypeVar("Job")


class JobSource(ABC, Generic[Job]):
    """派发器向任务族要活的两个接口：兜底扫描和原子领取。

    派发器靠这两个方法知道自己该干什么，它自己不查表；实现放在拥有任务表的模块里。
    """

    @abstractmethod
    async def scan(self, limit: int) -> list[JobCandidate]:
        """列出当前可以领取的任务，用于兜底补漏。

        Args:
            limit: 最多返回几条。

        Returns:
            候选任务；没有时返回空列表。
        """

    @abstractmethod
    async def claim(self, candidate: JobCandidate) -> Job | None:
        """领取一条任务。

        Args:
            candidate: 队列里拿到的钥匙。

        Returns:
            领取成功时返回执行需要的数据；已被别人领走、已经作废或还没到期时返回 None。
        """


class JobExecutor(ABC, Generic[Job]):
    """派发器把领到的任务交给谁干。

    和来源分开：找活失败在数据库，干活失败在生成。两者的重试、超时、
    测试替身都不一样，放在一个类里调用方没法只替换一半。
    """

    @abstractmethod
    async def execute(self, job: Job) -> None:
        """执行一条已经领取的任务。

        Args:
            job: claim 返回的数据。
        """
