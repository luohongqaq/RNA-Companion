"""定义对话交接、手动封存和记忆取材共用的摘要状态与快照引用。

压缩仓储优先返回已发布摘要的覆盖终点，没有快照时返回任务的冻结点。
自动换窗可按冻结点保留尾部，手动封存必须等摘要实际覆盖目标轮次。
记忆按快照标识精确重读前驱摘要，读到的是普通 JSON 副本，不是压缩模块的内部类型。
任务领取、摘要正文和持久化快照留在压缩模块。
"""

from dataclasses import dataclass
from typing import Literal

from shared.errors import BusinessError


__all__ = [
    "CompactionState",
    "PredecessorContext",
    "SnapshotHashMismatch",
    "SnapshotNotFound",
    "SnapshotOwnershipMismatch",
    "SnapshotUnavailable",
]


@dataclass(frozen=True)
class CompactionState:
    """摘要边界与进度，尚无摘要或任务时边界为空。

    Attributes:
        through_turn_seq: 已发布摘要的覆盖终点，或待处理压缩任务的冻结点；尚无时为 None。
        status: 当前压缩状态，取值为 pending、ready 或 failed。
    """

    through_turn_seq: int | None
    status: Literal["pending", "ready", "failed"]

    def covers(self, turn_seq: int) -> bool:
        """判断已发布的摘要是否覆盖指定轮次。"""
        return (
            self.status == "ready"
            and self.through_turn_seq is not None
            and self.through_turn_seq >= turn_seq
        )


@dataclass(frozen=True)
class PredecessorContext:
    """一份已发布摘要快照的公开读模型。

    记忆模块只凭这些字段核对和组装前情，不导入压缩模块的内部快照与文档类型。

    Attributes:
        window_id: 快照所属窗口。
        snapshot_id: 快照标识。
        from_turn_seq: 覆盖范围的起点。
        through_turn_seq: 覆盖范围的终点。
        summary_text: 渲染后的摘要正文。
        content_hash: 摘要正文的哈希。
        summary_json: 结构化摘要的普通 JSON 副本；旧快照可能为空。
        source_turn_ids: 各分区 source_refs 明列的轮次，去重排序。
    """

    window_id: str
    snapshot_id: str
    from_turn_seq: int
    through_turn_seq: int
    summary_text: str
    content_hash: str
    summary_json: dict[str, object] | None
    source_turn_ids: tuple[str, ...]


class SnapshotNotFound(BusinessError):
    """指定的摘要快照不存在。"""

    code = "snapshot_not_found"


class SnapshotOwnershipMismatch(BusinessError):
    """快照属于另一个窗口。"""

    code = "snapshot_ownership_mismatch"


class SnapshotUnavailable(BusinessError):
    """快照不再可用，例如已经被丢弃。"""

    code = "snapshot_unavailable"


class SnapshotHashMismatch(BusinessError):
    """摘要正文与记录的哈希不符。"""

    code = "snapshot_hash_mismatch"
