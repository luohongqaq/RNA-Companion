"""提供保广度、补深度的通用两轮候选分配算法。

供记忆在线精排候选筛选与召回展示分页共用：第一轮优先覆盖不同分组以保证广度，
第二轮放开分组限制按原相关性顺序补充深度，可选支持成本预算上限。本模块为纯算法，
不依赖业务类型或外部基础设施。
"""

from collections.abc import Callable, Sequence
from typing import TypeVar


Item = TypeVar("Item")
GroupKey = TypeVar("GroupKey")


class TwoRoundAllocator:
    """在数量与可选预算上限内执行“先保广度、再补深度”的两轮分配。"""

    @staticmethod
    def allocate(
        items: Sequence[Item],
        *,
        group_key: Callable[[Item], GroupKey],
        limit: int,
        distinct_target: int,
        cost_fn: Callable[[Item], int] | None = None,
        budget: int | None = None,
    ) -> tuple[Item, ...]:
        """按两轮规则从已排序候选中挑选子集，并恢复原排序输出。

        第一轮按输入顺序为每个尚未覆盖的分组各选 1 项，最多选满 distinct_target
        （且不超过 limit）。第二轮放开分组限制，从剩余项中按原顺序补齐至 limit。
        若提供了 budget 与 cost_fn，超过剩余预算的项会被暂时跳过并尝试后续较短项。

        Args:
            items: 已按相关性降序排列的候选序列。
            group_key: 提取候选项所属分组键（如文档标识）的函数。
            limit: 本次分配允许选出的最大条数，必须为正整数。
            distinct_target: 第一轮优先覆盖的不同分组目标数，必须为非负整数。
            cost_fn: 可选单条成本计算函数（如 Token 计数）。
            budget: 可选总成本硬上限；省略时不限制成本。

        Returns:
            按原始输入顺序排列的入选候选项元组。

        Raises:
            ValueError: limit 非正整数、distinct_target 为负或 budget 配置不合法。
        """
        if type(limit) is not int or limit <= 0:
            raise ValueError("分配上限 limit 必须为正整数。")
        if type(distinct_target) is not int or distinct_target < 0:
            raise ValueError("第一轮覆盖目标 distinct_target 不能为负数。")
        if budget is not None:
            if type(budget) is not int or budget <= 0:
                raise ValueError("总预算 budget 必须为正整数。")
            if cost_fn is None:
                raise ValueError("设置总预算 budget 时必须提供 cost_fn。")

        if not items:
            return ()

        first_round_cap = min(distinct_target, limit)
        selected_indices: set[int] = set()
        seen_groups: set[GroupKey] = set()
        remaining_budget = budget

        # 1. 第一轮：优先覆盖不同分组，防止单个热门分组挤占全部名额。
        for index, item in enumerate(items):
            if len(selected_indices) >= first_round_cap:
                break
            key = group_key(item)
            if key in seen_groups:
                continue
            cost = cost_fn(item) if (cost_fn is not None and remaining_budget is not None) else 0
            if remaining_budget is not None and cost > remaining_budget:
                continue
            selected_indices.add(index)
            seen_groups.add(key)
            if remaining_budget is not None:
                remaining_budget -= cost

        # 2. 第二轮：放开分组限制，按原相关性顺序补充高相关候选项。
        for index, item in enumerate(items):
            if len(selected_indices) >= limit:
                break
            if index in selected_indices:
                continue
            cost = cost_fn(item) if (cost_fn is not None and remaining_budget is not None) else 0
            if remaining_budget is not None and cost > remaining_budget:
                continue
            selected_indices.add(index)
            if remaining_budget is not None:
                remaining_budget -= cost

        # 3. 恢复原始相关性顺序输出，保证高分项始终排在前面。
        return tuple(items[index] for index in sorted(selected_indices))
