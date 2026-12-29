"""定义独立事件卡按单角色用户活跃日计算冷却临界日期的领域类型与规则。

由 `MemoryRetentionService` 和 `store/retention/` 事务脚本共用。
遗忘时钟按单角色用户实际发言的当地日期推进（不按自然日历推进），确保长期未聊时
不会误忘旧事；由于半衰期与热池阈值固定，衰减条件等价于“最近获知/使用日期早于
最近第 24 个用户活跃日（`cutoff_date`）”，无需在内存中逐卡算分。
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from math import floor, log2


@dataclass(frozen=True)
class ActiveDays:
    """单个角色下用户发过消息的后端当地日期集合（按日期升序去重）。

    助手回复与后台任务不推进活跃日时钟：用户没和该角色说话的日子不消耗记忆，
    避免用户隔一段时间回来后记忆全部被清空。

    Attributes:
        days: 按日期升序排列、已去重的用户发言当地日期元组。
    """

    days: tuple[date, ...] = ()

    @classmethod
    def of(cls, days: Iterable[date]) -> ActiveDays:
        """去重并按升序归一化活跃日期。

        Args:
            days: 原始活跃日期序列。

        Returns:
            排序去重后的 `ActiveDays`。
        """
        return cls(tuple(sorted(set(days))))

    def __bool__(self) -> bool:
        """判断是否至少包含一个活跃日。"""
        return bool(self.days)

    def elapsed_since(self, start: date, *, until: date) -> int:
        """计算 `start` 之后、`until` 当天以内经过的活跃天数（`start` 当天本身不算）。

        Args:
            start: 起算日期（最近获知日与最近召回使用日中的较晚者）。
            until: 截止检查日期（通常为后端当地今天）。

        Returns:
            经过的用户活跃天数；`start > until` 时返回 0。
        """
        if start > until:
            return 0
        return bisect_right(self.days, until) - bisect_right(self.days, start)


class EventCardRetentionPolicy:
    """独立事件卡按活跃日半衰期衰减的留存判定策略。

    半衰期为 7 个活跃日、热池阈值为 0.1；恰好等于阈值仍留在热池，
    经过第 24 个活跃日（`0.5 ** (24 / 7) ≈ 0.0928 < 0.1`）后转入冷池。
    """

    # 半衰期：每经过 7 个该角色的用户活跃日，独立事件卡留存分衰减一半。
    HALF_LIFE_DAYS: int = 7
    # 热池最低留存分：低于该阈值时认为可淡出移入冷池。
    HOT_THRESHOLD: float = 0.1
    # 触发冷却所需的最小活跃日数（严格超过阈值对应的 23 天，即 24 个活跃日）。
    COLD_AFTER_ACTIVE_DAYS: int = floor(-HALF_LIFE_DAYS * log2(HOT_THRESHOLD)) + 1

    @classmethod
    def cooling_cutoff_date(cls, active_days: ActiveDays) -> date | None:
        """根据角色最近活跃日计算冷却临界日期 `cutoff_date`。

        当且仅当卡片的获知日和最近召回使用日均严格早于 `cutoff_date` 时，其后才
        经过至少 `COLD_AFTER_ACTIVE_DAYS`（24）个活跃日，应当转入冷池。
        若该角色累计活跃日不足 24 天，则不可能有任何卡片到期，返回 None。

        Args:
            active_days: 该角色截至检查日的升序用户活跃日集合。

        Returns:
            冷却临界日期；活跃日不足冷却门槛时返回 None。
        """
        if len(active_days.days) < cls.COLD_AFTER_ACTIVE_DAYS:
            return None
        return active_days.days[-cls.COLD_AFTER_ACTIVE_DAYS]

    @classmethod
    def evaluate_score(cls, mentioned_on: date, today: date, active_days: ActiveDays) -> float:
        """计算事件卡在指定日期的留存分数（供展示或校验阈值等价性）。

        Args:
            mentioned_on: 事件卡的起算日期。
            today: 当前评估日期（后端当地日期）。
            active_days: 该角色的用户活跃日集合。

        Returns:
            位于 `(0, 1]` 区间的留存分。
        """
        elapsed_days = active_days.elapsed_since(mentioned_on, until=today)
        return 0.5 ** (elapsed_days / cls.HALF_LIFE_DAYS)


@dataclass(frozen=True)
class EventCardCoolingResult:
    """单个角色执行一次事件卡冷却后的落库结果。

    Attributes:
        character_id: 所属角色标识。
        cooled_card_ids: 本次实际转入冷池并从活跃快照移除的事件卡标识元组。
        snapshot_version: 本次冷却推进后的目录快照版本号；无卡片冷却时为 None。
    """

    character_id: str
    cooled_card_ids: tuple[str, ...] = ()
    snapshot_version: int | None = None
