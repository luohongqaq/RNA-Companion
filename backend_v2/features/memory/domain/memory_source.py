"""组织本窗与前驱窗口的记忆素材。

日记和事件共用前驱摘要及尾部原文的选取规则。
前驱摘要的覆盖范围与原文尾部独立，允许重叠或留有空档。
"""

from dataclasses import dataclass


TAIL_TURNS_WITH_SUMMARY = 4
TAIL_TURNS_WITHOUT_SUMMARY = 8


@dataclass(frozen=True)
class TurnRange:
    """同一窗口内的闭区间，所属窗口和用途由持有该范围的对象指定。

    Attributes:
        from_turn_seq: 区间起点，从 1 开始。
        through_turn_seq: 区间终点，包含在内。
    """

    from_turn_seq: int
    through_turn_seq: int

    def __post_init__(self) -> None:
        """拒绝无效或倒置的轮次范围。

        Raises:
            ValueError: 起点小于 1 或终点早于起点。
        """
        if not 1 <= self.from_turn_seq <= self.through_turn_seq:
            raise ValueError("前驱轮次范围无效")


@dataclass(frozen=True)
class PredecessorSummary:
    """前驱窗口已发布的摘要。

    Attributes:
        snapshot_id: 快照标识。
        text: 渲染后的摘要正文。
        coverage: 摘要覆盖的前驱轮次范围。
        source_turn_ids: 摘要明确引用的轮次标识，不代表整个覆盖范围。
    """

    snapshot_id: str
    text: str
    coverage: TurnRange
    source_turn_ids: tuple[str, ...]
