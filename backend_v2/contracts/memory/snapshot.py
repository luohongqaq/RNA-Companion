"""定义角色记忆目录快照的版本水位、时间覆盖范围与历史清理结果。

供在线召回（`MEMORY_TIME_COVERAGE` 与版本锚定）及后台定期快照历史清理共用。
"""

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class MemorySnapshotVersion:
    """角色当前已提交的目录版本与仍可完整读取的最早版本。

    Attributes:
        character_id: 角色标识。
        current_version: 当前已提交的最新目录快照版本号。
        oldest_available_version: 尚未被清理、仍可完整读取的最早目录快照版本号。
    """

    character_id: str
    current_version: int
    oldest_available_version: int


@dataclass(frozen=True)
class MemorySnapshotCoverage:
    """指定目录快照版本下角色三类正式记忆的数量与时间覆盖范围。

    供在线召回输入 `MEMORY_TIME_COVERAGE` 使用，同时用于判断是否存在可语义检索的
    独立事件卡或主题记忆。
    """

    character_id: str
    snapshot_version: int
    daily_count: int = 0
    daily_earliest_date: date | None = None
    daily_latest_date: date | None = None
    event_count: int = 0
    event_earliest_date: date | None = None
    event_latest_date: date | None = None
    topic_count: int = 0

    @property
    def has_searchable_facts(self) -> bool:
        """判断当前快照中是否存在可参与语义检索的独立事件卡或主题。

        Returns:
            至少存在一张独立事件卡或一个主题时返回 True。
        """
        return self.event_count > 0 or self.topic_count > 0

    @property
    def is_empty(self) -> bool:
        """判断当前快照下三类正式记忆是否全部为空。

        Returns:
            日记、独立事件卡和主题数量均为 0 时返回 True。
        """
        return self.daily_count == 0 and self.event_count == 0 and self.topic_count == 0

    def to_prompt_dict(self) -> dict[str, object]:
        """转换为选材模型可见的 `MEMORY_TIME_COVERAGE` 结构化字典。

        Returns:
            包含三类记忆数量及最早/最晚日期的字典。
        """
        return {
            "daily": {
                "count": self.daily_count,
                "earliest_date": self.daily_earliest_date.isoformat() if self.daily_earliest_date else None,
                "latest_date": self.daily_latest_date.isoformat() if self.daily_latest_date else None,
            },
            "event": {
                "count": self.event_count,
                "earliest_date": self.event_earliest_date.isoformat() if self.event_earliest_date else None,
                "latest_date": self.event_latest_date.isoformat() if self.event_latest_date else None,
            },
            "topic": {
                "count": self.topic_count,
            },
        }


@dataclass(frozen=True)
class SnapshotCleanupResult:
    """一次角色快照目录历史清理的统计结果。

    Attributes:
        character_id: 本次执行清理的角色标识。
        deleted_rows: 本次物理删除的历史快照目录行数。
        oldest_available_version: 清理后仍可完整读取的最早目录快照版本号。
    """

    character_id: str
    deleted_rows: int
    oldest_available_version: int
