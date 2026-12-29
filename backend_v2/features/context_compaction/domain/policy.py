"""窗口政策：额度、水位和一次判定该做什么。

压缩服务传入本窗口的对话 token 数，策略根据水位决定是否准备摘要或交接。
冻结到哪一轮由服务结合完整轮数计算，任务登记交给仓储。
"""

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite


class HandoffAction(StrEnum):
    """一次判定之后该做什么。"""

    NONE = "none"
    PREPARE = "prepare"
    HANDOFF = "handoff"


@dataclass(frozen=True)
class HandoffPolicy:
    """窗口额度与交接水位。

    窗口只记对话，摘要和材料不占这个额度；所以这里没有"摘要预算"参与判定。

    Attributes:
        window_tokens: 窗口额度，只记对话。
        prepare_ratio: 到这个比例先登记摘要任务，不阻塞对话。
        hard_ratio: 到这个比例就在完整轮边界交接：下一轮落在新窗口里。
        retain_turns: 正常交接时逐字保留的最近轮数。
        summary_ratio: 摘要输出上限占窗口的比例。
        summary_target_ratio: 摘要写作目标占输出上限的比例；低于上限，不贴着写。
    """

    window_tokens: int = 8192
    prepare_ratio: float = 0.80
    hard_ratio: float = 0.95
    retain_turns: int = 4
    summary_ratio: float = 0.20
    summary_target_ratio: float = 0.60

    def __post_init__(self) -> None:
        """校验额度、比例与保留轮数。

        Raises:
            ValueError: 额度不是正数、比例越界，或保留轮数为负。
        """
        if type(self.window_tokens) is not int or self.window_tokens <= 0:
            raise ValueError("窗口额度必须是正整数。")
        for name in ("prepare_ratio", "hard_ratio", "summary_ratio", "summary_target_ratio"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
                raise ValueError(f"{name} 必须是有限数值。")
        if not 0 < self.prepare_ratio < self.hard_ratio <= 1:
            raise ValueError("比例必须满足 0 < 准备比例 < 硬线 <= 1。")
        if not 0 < self.summary_ratio < 1:
            raise ValueError("摘要比例必须在 0 和 1 之间。")
        if not 0 < self.summary_target_ratio < 1:
            raise ValueError("摘要目标比例必须在 0 和 1 之间。")
        if type(self.retain_turns) is not int or self.retain_turns < 0:
            raise ValueError("保留轮数必须是非负整数。")

    @property
    def summary_limit_tokens(self) -> int:
        """摘要输出上限：窗口的一小部分，最少 1000。

        Returns:
            这次生成最多写多少 token 的摘要。
        """
        return max(1000, int(self.window_tokens * self.summary_ratio))

    @property
    def summary_target_tokens(self) -> int:
        """摘要写作目标：比上限低，模型才不会贴着上限写。

        Returns:
            这次想让模型写到的 token 数。
        """
        return max(1, int(self.summary_limit_tokens * self.summary_target_ratio))

    @property
    def hard_line_tokens(self) -> int:
        """窗口硬线的 token 数：到这个数就在完整轮边界交接。

        Returns:
            窗口额度乘硬线比例，向下取整。
        """
        return int(self.window_tokens * self.hard_ratio)

    def decide(self, dialogue_tokens: int) -> HandoffAction:
        """按用量与水位决定交接动作。

        硬线优先：到硬线就交接，不再登记新的摘要。

        Args:
            dialogue_tokens: 本窗口已使用的对话 token 数。

        Returns:
            继续、登记摘要，还是交接。
        """
        if dialogue_tokens >= self.hard_line_tokens:
            return HandoffAction.HANDOFF
        if dialogue_tokens >= self.window_tokens * self.prepare_ratio:
            return HandoffAction.PREPARE
        return HandoffAction.NONE