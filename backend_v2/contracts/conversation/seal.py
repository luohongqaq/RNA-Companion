"""定义手动封存的目标、请求进度和取消结果。

交接服务和仓储共用封存请求，首次受理、幂等重放和状态查询返回相同的业务类型。
摘要覆盖范围决定何时完成封存，状态变更由仓储事务提交，HTTP 状态码由路由选择。
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class SealTarget(StrEnum):
    """一次封存封到哪一层。"""

    WINDOW = "window"
    CONVERSATION = "conversation"


class SealState(StrEnum):
    """一次封存请求走到哪一步了。"""

    PENDING = "pending"
    DONE = "done"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class SealRequest:
    """用户发起的一次封存：封哪个窗口、封到哪一层、走到哪一步了。

    Attributes:
        request_id: 客户端生成的幂等标识。
        conversation_id: 发起封存的对话。
        window_id: 要封的窗口。
        target: 封窗口还是封整条对话。
        state: pending / done / cancelled。
        through_turn_seq: 这份摘要要覆盖到的最后一轮。
        result_window_id: 封好之后开出来的新窗口。
        result_conversation_id: 对话级封存开出来的新对话；窗口级为空。
        created_at: 发起时间。
        finished_at: 完成或取消的时间。
    """

    request_id: str
    conversation_id: str
    window_id: str
    target: SealTarget
    state: SealState
    through_turn_seq: int
    result_window_id: str | None
    result_conversation_id: str | None
    created_at: datetime
    finished_at: datetime | None


@dataclass(frozen=True)
class CancelSealResult:
    """本次实际取消的封存请求标识，未取消任何请求时为空。

    Attributes:
        request_id: 被取消的封存请求标识；无可取消请求时为 None。
    """

    request_id: str | None

    @property
    def cancelled(self) -> bool:
        """本次调用是否将待处理请求改为已取消。"""
        return self.request_id is not None
