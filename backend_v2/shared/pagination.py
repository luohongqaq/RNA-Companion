"""按连续顺序或两轮排名选择一页记录。

调用方提供候选、分组和成本，负责持久化游标和裁剪超长首项。
"""

from collections.abc import Callable, Sequence
from typing import TypeVar

from .allocation import TwoRoundAllocator

Item = TypeVar("Item")


class SequentialPaginator:
    """依次消费当前数据库页，保留尚未展示的尾部。"""

    @staticmethod
    def advance(cursor: str | None, consumed: int, size: int, next_cursor: str | None) -> tuple[str | None, int]:
        """返回下次查询的数据库游标与页内偏移。

        Args:
            cursor: 读取本页用的游标。
            consumed: 本页累计已展示的记录数。
            size: 本页实际记录数。
            next_cursor: 数据库签发的下一页游标。

        Returns:
            本页未读完时继续读本页，否则从下一页首条开始。
        """
        if consumed < size:
            return cursor, consumed
        return next_cursor, 0


class RankedPaginator:
    """对未展示候选进行两轮分配，允许跳过超出剩余预算的条目。"""

    @staticmethod
    def select(
        candidates: Sequence[Item], *, group_key: Callable[[Item], object],
        cost: Callable[[Item], int], limit: int, distinct_target: int, budget: int,
    ) -> tuple[Item, ...]:
        """选取一页，若整页都放不下则交给调用方裁剪首项。

        Args:
            candidates: 去除已读项后的有序候选。
            group_key: 同一文档的分组标识。
            cost: 单项正文成本。
            limit: 本页数量上限。
            distinct_target: 第一轮优先覆盖的分组数。
            budget: 本页总成本上限。

        Returns:
            按原顺序排列的入选项。
        """
        selected = TwoRoundAllocator.allocate(
            candidates, group_key=group_key, cost_fn=cost, limit=limit,
            distinct_target=distinct_target, budget=budget,
        )
        return selected or tuple(candidates[:1])
