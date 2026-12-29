"""定义窗口查询、改名和交接所需的窗口信息与完整轮用量。

窗口携带所属对话标识供业务调用方使用，HTTP 路由按响应模型筛选字段。
窗口页按序号从新到旧排列，调用方将下一页游标原样传回服务。
SealedWindowFacts 描述一个已封存窗口，供记忆模块按封存顺序扫描登记。
"""

from dataclasses import dataclass
from datetime import date, datetime


@dataclass(frozen=True)
class Window:
    """一段上下文窗口的读视图。

    title 为空表示用户没起名字，界面按 created_at 到 sealed_at 的时间区间显示。

    Attributes:
        window_id: 窗口唯一标识。
        conversation_id: 所属对话标识。
        window_seq: 窗口在对话内的递增序号。
        status: 窗口当前生命周期状态。
        title: 用户设置的窗口标题；未设置时为 None。
        created_at: 窗口创建 UTC 时间。
        sealed_at: 窗口封存 UTC 时间；尚未封存时为 None。
    """

    window_id: str
    conversation_id: str
    window_seq: int
    status: str
    title: str | None
    created_at: datetime
    sealed_at: datetime | None


@dataclass(frozen=True)
class WindowPage:
    """一页窗口，按序号从新到旧。

    Attributes:
        items: 本页的窗口。
        next_cursor: 下一页的游标；None 表示没有更旧的了。
    """

    items: tuple[Window, ...]
    next_cursor: int | None


@dataclass(frozen=True)
class WindowUsage:
    """一个窗口已经用掉的对话空间。

    只算本窗口自己的完整轮：用户消息与角色回复。继承的摘要和尾部原文都是带入
    材料，进提示词但不占窗口额度，所以新窗口总是从零开始。

    Attributes:
        dialogue_tokens: 本窗口完整轮的对话 token 数。
        dialogue_turns: 本窗口的完整轮数。
    """

    dialogue_tokens: int
    dialogue_turns: int

    def __post_init__(self) -> None:
        """校验两个数都是非负整数。

        Raises:
            ValueError: 有负数或不是整数。
        """
        for name in ("dialogue_tokens", "dialogue_turns"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} 必须是非负整数。")


@dataclass(frozen=True)
class SealedWindowFacts:
    """一个已封存窗口的登记事实。

    记忆模块按封存顺序翻页扫描，只凭这些字段决定要登记哪些日期的事件；
    消息正文和标识留在执行期由窗口原文读取，登记阶段不读正文。

    Attributes:
        window_id: 窗口标识。
        conversation_id: 所属对话。
        character_id: 角色标识。
        predecessor_window_id: 直接前驱窗口；没有前驱时为 None。
        sealed_at: 封存时间（UTC）。
        through_turn_seq: 最后一个完整轮的序号；没有完整轮时为 0。
        complete_count: 完整轮数。完整轮指回合已完成，且恰有一条角色回复
            与本轮记录的采用结果一致。
        turn_total: 窗口里的全部轮数，包含未完成和残缺的轮。
        attribution_dates: 完整轮按首条用户消息归属的本地日期，去重升序。
            跨午夜的一轮只记首条消息那一天。

    Raises:
        ValueError: 轮数不是非负整数，或封存时间不带时区。
    """

    window_id: str
    conversation_id: str
    character_id: str
    predecessor_window_id: str | None
    sealed_at: datetime
    through_turn_seq: int
    complete_count: int
    turn_total: int
    attribution_dates: tuple[date, ...]

    def __post_init__(self) -> None:
        """校验轮数与封存时间的基本形状。

        Raises:
            ValueError: 轮数不是非负整数，或封存时间不带时区。
        """
        for name in ("through_turn_seq", "complete_count", "turn_total"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} 必须是非负整数。")
        if self.sealed_at.tzinfo is None:
            raise ValueError("sealed_at 必须带时区。")

    def is_intact(self) -> bool:
        """判断窗口的轮次统计是否自洽，能不能交给记忆登记。

        正常封存的窗口以完整轮结尾：总轮数、完整轮数和最后完整轮序号三者相等，
        且至少有一轮。不相等的窗口是残缺数据，登记方应报告并跳过，不能当成空窗。

        Returns:
            统计自洽时为 True。
        """

        return (
            self.turn_total > 0
            and self.turn_total == self.complete_count == self.through_turn_seq
        )


@dataclass(frozen=True)
class WindowSealedEvent:
    """一次待确认的封存交付，每个窗口只封存一次，窗口标识同时作为事件标识。

    Attributes:
        facts: 已封存窗口的登记事实摘要。
        has_due_successor: 查询时同角色是否还有已到期的后续封存事件。
    """

    facts: SealedWindowFacts
    # 查询时同角色还有已到期的后续事件，当前事件确认后可立即续扫。
    has_due_successor: bool = False

    @property
    def event_id(self) -> str:
        """返回跨重试稳定的交付标识。

        Returns:
            来源窗口标识，同一窗口的重复交付共用此值。
        """
        return self.facts.window_id
