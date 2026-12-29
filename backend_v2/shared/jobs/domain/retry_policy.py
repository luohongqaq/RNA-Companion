"""根据任务族指定的等待时间表决定能否重试以及等待多久。

仓储传入本次失败后的累计次数，按返回的间隔计算下次可领取时间。
永久失败由业务方直接结束，策略不读取时钟，也不负责调度。
"""

from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True)
class RetryPolicy:
    """按失败顺序排列的重试间隔，单位为秒。空元组表示不重试。

    Attributes:
        delays: 按累计失败次数依次取用的退避等待秒数元组。
    """

    delays: tuple[int, ...]

    def __post_init__(self) -> None:
        """拒绝可变时间表和无效间隔。

        Raises:
            ValueError: 时间表不是元组或等待秒数不是正整数。
        """
        if not isinstance(self.delays, tuple) or any(type(n) is not int or n <= 0 for n in self.delays):
            raise ValueError("重试间隔必须是由正整数秒数组成的元组。")

    def should_retry(self, failure_count: int) -> bool:
        """判断当前失败后是否还可重试。

        Args:
            failure_count: 刚记录的累计失败次数，从 1 开始。

        Returns:
            时间表中还有对应间隔时为 True。
        """
        return type(failure_count) is int and 1 <= failure_count <= len(self.delays)

    def retry_delay(self, failure_count: int) -> timedelta:
        """取得本次失败对应的等待间隔。

        Args:
            failure_count: 刚记录的累计失败次数，从 1 开始。

        Returns:
            下一次领取前最少等待的时长。

        Raises:
            ValueError: 次数无效或没有剩余的重试机会。
        """
        if not self.should_retry(failure_count):
            raise ValueError("失败次数不在可重试范围内。")
        return timedelta(seconds=self.delays[failure_count - 1])
