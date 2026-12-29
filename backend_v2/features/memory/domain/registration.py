"""定义记忆生产链、按窗登记请求和事件消费结果。

每条链在独立事务里写入任务和登记记录。所有启用的链都已登记后，
消费循环才确认来源事件。生成任务的执行进度由任务表维护。
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class RegistrationStatus(StrEnum):
    """单个窗口在一条生产链上的登记结果。"""

    CREATED = "created"
    EXISTS = "exists"  # 该窗口在本链已登记，事件重投时可直接跳过本链。
    BUSY = "busy"  # 目标被其他任务占用，本链尚未登记，封存事件需要稍后重试。


class MemoryChain(StrEnum):
    """登记链：日记、事件、主题与用户画像各记各的进度。"""

    DAILY = "daily"
    EVENT = "event"
    TOPIC = "topic"
    PROFILE = "profile"


@dataclass(frozen=True)
class MemoryRegistration:
    """一窗一链的登记请求。

    Attributes:
        window_id: 来源窗口。
        chain: 哪一条链。
        character_id: 角色标识。
        predecessor_window_id: 直接前驱窗口。
        source_order: 主题批次的登记次序。
        sealed_at: 来源窗口的封存时间，日记据此排队。
    """

    window_id: str
    chain: MemoryChain
    character_id: str
    predecessor_window_id: str | None = None
    source_order: int = 0
    sealed_at: datetime | None = None


@dataclass(frozen=True)
class RegistrationResult:
    """一批封存事件的登记统计及是否需要立即续扫。

    Attributes:
        registered: 本批新创建的任务登记数量。
        acknowledged: 本批已全部登记完成并确认消费的事件数量。
        failed: 本批登记失败的事件数量。
        has_more: 是否仍有到期事件需要立即继续扫描。
    """

    registered: int
    acknowledged: int
    failed: int
    has_more: bool
