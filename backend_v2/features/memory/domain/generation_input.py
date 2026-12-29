"""描述多种记忆任务共用的生成材料。

输入处理器负责接入角色及对话契约，领域层只记录材料的分组和归属。
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from .job_progress import MemoryJobProgress
from .memory_source import PredecessorSummary


Turn = TypeVar("Turn")
Inherited = TypeVar("Inherited")


@dataclass(frozen=True)
class WindowContext(Generic[Turn, Inherited]):
    """本次处理的回合与首窗背景、前驱来源和前驱摘要。

    Attributes:
        current_turns: 单窗归属轮次；补写时包含多个待处理窗口的当日轮次。
        earlier_date_turns: 首窗内早于归属日期的背景轮次。
        predecessor_source: 前驱窗口标识、覆盖位置和尾部原文。
        predecessor_summary: 前驱窗口已发布的摘要内容；无前驱摘要时为 None。
    """

    current_turns: tuple[Turn, ...]  # 单窗归属轮，补写时包含多个待处理窗口的当日轮。
    earlier_date_turns: tuple[Turn, ...]  # 首窗内早于归属日的背景轮。
    predecessor_source: Inherited | None  # 包含前驱窗口标识、覆盖位置和尾部原文。
    predecessor_summary: PredecessorSummary | None


@dataclass(frozen=True)
class GenerationInput:
    """事件或主题的模型材料及该批次专用的引用还原和业务校验方法。

    Attributes:
        payload: 准备发给模型的脱敏结构化输入材料字典。
        validate: 还原模型引用并执行业务校验的回调函数。
        user_appellation: 生成时使用的用户称呼。
    """

    payload: dict[str, Any]
    validate: Callable[[dict[str, Any]], MemoryJobProgress]
    user_appellation: str = ""
