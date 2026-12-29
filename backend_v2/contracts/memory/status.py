"""定义窗口记忆生产状态与向量索引重建结果的公开契约。

供窗口状态 HTTP 接口与向量索引重建运维入口使用。
"""

from dataclasses import dataclass
from enum import StrEnum


class WindowMemoryState(StrEnum):
    """按窗口汇总已启用的记忆生产链，只有失败时可人工重试。"""

    NONE = "none"              # 记忆生产未启用，或旧迁移窗口没有任何任务记录。
    PROCESSING = "processing"  # 包括等待登记、前置任务和自动退避。
    FAILED = "failed"
    DONE = "done"  # 包括后窗补写和审核后决定暂存的事件卡。


@dataclass(frozen=True)
class IndexRebuildResult:
    """一次向量索引重建的统计结果。

    Attributes:
        event_cards: 本次重建处理的独立事件卡文档数。
        topics: 本次重建处理的主题文档数。
        event_points: 写入独立事件卡向量集合的向量点数。
        topic_points: 写入主题向量集合的向量点数。
        character_id: 仅重建单个角色时的角色标识；全量重建时为 None。
    """

    event_cards: int
    topics: int
    event_points: int
    topic_points: int
    character_id: str | None = None
