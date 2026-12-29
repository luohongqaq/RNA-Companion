"""定义角色记忆目录快照的文档类型和发布变更。

发布事务脚本按文档的目标状态维护版本区间，查询和分页沿用相同的类型枚举。
对外公开的快照版本、分页目录和按版本详情定义在 contracts.memory。
"""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum


class SnapshotMemoryType(StrEnum):
    """快照目录中记录的四类正式记忆。"""

    DAILY = "daily"
    EVENT = "event"
    TOPIC = "topic"
    PROFILE = "profile"


@dataclass(frozen=True)
class MemorySnapshotChange:
    """描述单篇正式文档在一次发布或撤下后的目标快照状态。

    revision 为 None 表示该文档不再可见或不再提供关联检索，需要关闭当前活跃区间。
    linked_topic_id 仅在已结算事件卡映射到正式主题时填写。

    Attributes:
        memory_type: 变更所属的快照记忆类型。
        document_id: 正式记忆文档标识。
        revision: 目标正式正文版本号；关闭活跃区间时为 None。
        linked_topic_id: 已归属主题的事件卡关联的主题标识；其他情况为 None。
        memory_date: 日记或独立事件卡的日期；主题或关闭区间时为 None。
        updated_at: 目标记录的更新 UTC 时间；未指定时由发布事务填入。
    """

    memory_type: SnapshotMemoryType
    document_id: str
    revision: int | None
    linked_topic_id: str | None = None
    memory_date: date | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        """校验目标目录状态的字段合法性。"""
        if not self.document_id.strip():
            raise ValueError("文档标识不能为空")
        if self.revision is not None and self.revision <= 0:
            raise ValueError("正文版本号必须为正整数")
        if self.linked_topic_id is not None and self.memory_type is not SnapshotMemoryType.EVENT:
            raise ValueError("只有事件卡允许设置关联主题映射")
        if self.revision is None and self.linked_topic_id is not None:
            raise ValueError("关闭区间时不能同时设置关联主题")
        if self.revision is not None:
            if self.memory_type is SnapshotMemoryType.DAILY and self.memory_date is None:
                raise ValueError("日记目录项必须提供归属日期")
            if (
                self.memory_type is SnapshotMemoryType.EVENT
                and self.linked_topic_id is None
                and self.memory_date is None
            ):
                raise ValueError("独立事件目录项必须提供获知日期")
            if self.memory_type is SnapshotMemoryType.TOPIC and self.memory_date is not None:
                raise ValueError("主题目录项不记录单一日期")
            if self.memory_type is SnapshotMemoryType.PROFILE and self.memory_date is not None:
                raise ValueError("用户画像目录项不记录单一日期")
