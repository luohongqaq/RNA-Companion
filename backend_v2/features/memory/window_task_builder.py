"""将已封存窗口的公开事实转换为各链的登记记录和任务。

MemoryProductionService 负责事件消费和提交。构造器把链标识与对应的任务规则放在一起，
只读取对话契约，向仓储交付记忆模块自己的类型，不访问数据库或生成模型。
"""

from abc import ABC, abstractmethod

from contracts.conversation import SealedWindowFacts
from shared.errors import InvalidStateError

from .domain.job import MemoryTask
from .domain.registration import MemoryChain, MemoryRegistration


class WindowTaskBuilder(ABC):
    """封存窗口登记规则，子类指定所属链和一窗需要登记的任务。"""

    chain: MemoryChain

    def __init_subclass__(cls, **kwargs: object) -> None:
        """要求每个子类带上一条具体的链。

        链决定登记行和任务落在哪条线上，漏写或写成字符串都会让任务静默挂到错的
        地方；在类定义时就报错，比等到登记窗口时 AttributeError 好查。

        Args:
            **kwargs: 透传给父类的子类定义参数。

        Raises:
            TypeError: 子类没有声明 chain，或声明的不是 MemoryChain。
        """

        super().__init_subclass__(**kwargs)
        chain = getattr(cls, "chain", None)
        if not isinstance(chain, MemoryChain):
            raise TypeError(
                f"{cls.__name__} 必须把 chain 声明成 MemoryChain，实际为 {chain!r}"
            )

    def registration_for(self, facts: SealedWindowFacts) -> MemoryRegistration:
        """保留来源窗口的封存时间，补登记时仍可按实际封存顺序排队。

        Args:
            facts: 已封存窗口的归属、完整轮统计和日期信息。

        Returns:
            该窗口在当前链上的登记记录。
        """
        return MemoryRegistration(
            window_id=facts.window_id,
            chain=self.chain,
            character_id=facts.character_id,
            predecessor_window_id=facts.predecessor_window_id,
            sealed_at=facts.sealed_at,
        )

    @abstractmethod
    def build_tasks(self, facts: SealedWindowFacts) -> tuple[MemoryTask, ...]:
        """根据已封存窗口的事实构造本链任务。

        Args:
            facts: 已封存窗口的归属、完整轮统计和日期信息。

        Returns:
            本次应与窗口登记记录一起写入的任务序列。
        """


class DailyTaskBuilder(WindowTaskBuilder):
    """每个归属日生成一条日记任务，归属日由对话模块按整轮计算。"""

    chain = MemoryChain.DAILY

    def build_tasks(self, facts: SealedWindowFacts) -> tuple[MemoryTask, ...]:
        """按窗口给出的日期排任务，不根据封存时间重新划分日期。

        Args:
            facts: 已封存窗口的归属、完整轮统计和日期信息。

        Returns:
            本次应与窗口登记记录一起写入的任务序列。

        Raises:
            InvalidStateError: 窗口不完整或日期集合与完整轮数不符。
        """
        # 一个窗口可能跨日。先核对整组日期，再按归属日各建一条任务。
        days = facts.attribution_dates
        if not facts.is_intact() or not days or len(days) > facts.complete_count:
            raise InvalidStateError("日记登记需要完整的封存窗口和有效的归属日期。")
        return tuple(
            MemoryTask.create_daily(
                window_id=facts.window_id, character_id=facts.character_id, memory_date=day,
            )
            for day in days
        )


class EventTaskBuilder(WindowTaskBuilder):
    """每个获知日生成一条事件提取任务，归属日按每轮首条用户消息本地日计算。"""

    chain = MemoryChain.EVENT

    def build_tasks(self, facts: SealedWindowFacts) -> tuple[MemoryTask, ...]:
        """按窗口给出的获知日拆出事件提取任务。

        Args:
            facts: 已封存窗口的归属、完整轮统计和日期信息。

        Returns:
            本次应与窗口登记记录及覆盖行一起写入的任务序列。

        Raises:
            InvalidStateError: 窗口不完整或日期集合与完整轮数不符。
        """
        days = facts.attribution_dates
        if not facts.is_intact() or not days or len(days) > facts.complete_count:
            raise InvalidStateError("事件登记需要完整的封存窗口和有效的获知日期。")
        return tuple(
            MemoryTask.extract_events(
                window_id=facts.window_id, character_id=facts.character_id, acquire_date=day,
            )
            for day in days
        )


class UserProfileTaskBuilder(WindowTaskBuilder):
    """每个完整封存窗口生成一条用户画像提取任务，按角色串行排队。"""

    chain = MemoryChain.PROFILE

    def build_tasks(self, facts: SealedWindowFacts) -> tuple[MemoryTask, ...]:
        """为一个已封存窗口构造单条用户画像提取任务。

        Args:
            facts: 已封存窗口的归属、完整轮统计和日期信息。

        Returns:
            包含单条 `EXTRACT_PROFILE` 任务的元组。

        Raises:
            InvalidStateError: 窗口缺少完整轮次。
        """
        if not facts.is_intact():
            raise InvalidStateError("用户画像登记需要完整的封存窗口。")
        return (
            MemoryTask.extract_profile(
                window_id=facts.window_id,
                character_id=facts.character_id,
            ),
        )
