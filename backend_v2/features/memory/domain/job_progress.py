"""管理任务过程数据和 result_json 的版本兼容。

任务类型决定如何还原业务进度。仓储写入时保留事务内最新的模型用量，
无版本号的旧记录在读取时拆分，下次写入才升级。登记表的回执不使用此格式。
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, fields
from typing import Self

from shared.errors import StoredPayloadError


SCHEMA_VERSION = 1


class MemoryJobProgress(ABC):
    """一次领取期间由各阶段依次替换的业务进度。"""

    def should_wake_topic_polling(self) -> bool:
        """判断任务完成后是否需要重新检查待处理事件增量。"""
        return False

    @staticmethod
    def read_candidate_revisions(data: dict[str, object]) -> dict[str, int]:
        """恢复已分配的候选号，缺省表示尚未领号或无需新增正文版本。"""
        values = data.get("candidate_revisions", {})
        if not isinstance(values, dict) or any(
            not isinstance(key, str) or not key or type(value) is not int or value < 1
            for key, value in values.items()
        ):
            raise StoredPayloadError("候选版本号清单损坏")
        return dict(values)

    @classmethod
    def check_fields(cls, data: dict[str, object]) -> None:
        """只接受具体进度类声明的字段，避免拼写错误随阶段提交落库。

        Args:
            data: 已完成版本转换的业务进度。

        Raises:
            StoredPayloadError: 出现当前任务未声明的字段。
        """
        allowed = {item.name for item in fields(cls)}
        if data.keys() - allowed:
            raise StoredPayloadError(f"{cls.__name__} 包含未知字段")

    @classmethod
    @abstractmethod
    def from_json(cls, data: dict[str, object]) -> Self:
        """从当前版本的进度字段恢复业务对象。

        Args:
            data: 已移除版本和用量的进度数据。

        Returns:
            对应任务类型的业务进度。
        """

    @abstractmethod
    def to_json(self) -> dict[str, object]:
        """序列化当前任务的业务进度。

        Returns:
            可写入 progress 的业务字段。
        """


@dataclass(frozen=True)
class JobProgressRecord:
    """任务 JSON 的持久化格式，进度和用量由不同的事务更新。

    Attributes:
        progress: 当前任务类型的业务进度字段字典。
        usage: 累计记录的各次模型调用用量字典列表。
        llm_call: 当前阶段的模型调用重放快照字典；无快照时为 None。
    """

    progress: dict[str, object]
    usage: list[dict[str, object]] = field(default_factory=list)
    llm_call: dict | None = None

    @classmethod
    def from_json(cls, value: object) -> Self:
        """识别存储版本并把旧版扁平字段拆成进度和用量。

        Args:
            value: 任务行中的 result_json，旧任务可能为空。

        Returns:
            当前格式的任务结果，不改写原记录。

        Raises:
            StoredPayloadError: 版本未知或字段结构损坏。
        """
        if value is None:
            return cls({})
        if not isinstance(value, dict):
            raise StoredPayloadError("记忆任务结果必须是对象")
        version = value.get("schema_version", 0)
        if type(version) is not int or version not in (0, SCHEMA_VERSION):
            raise StoredPayloadError("不支持的记忆任务 JSON 版本")
        # 旧记录把进度和用量平铺在一起，读取时先拆开，等下次写入再升级。
        if version == 0:
            if "progress" in value:
                raise StoredPayloadError("记忆任务进度缺少版本号")
            progress = {k: v for k, v in value.items() if k not in ("schema_version", "usage")}
        else:
            progress = value.get("progress")
            if not isinstance(progress, dict) or value.keys() - {"schema_version", "progress", "usage", "llm_call_progress"}:
                raise StoredPayloadError("记忆任务结果结构错误")
        # V0 在进度里重复记录窗口，早期升级到 V1 的任务也可能保留它。
        # 窗口归属始终从任务行读取，兼容处理时不修改原始 JSON。
        progress = dict(progress)
        progress.pop("window_id", None)
        usage = value.get("usage", [])
        if not isinstance(usage, list) or any(not isinstance(entry, dict) for entry in usage):
            raise StoredPayloadError("记忆任务用量必须是对象数组")
        return cls(progress, list(usage), value.get("llm_call_progress") if version else None)

    def to_json(self) -> dict[str, object]:
        """按当前版本序列化任务结果。

        Returns:
            包含版本号、业务进度和模型用量的字典。
        """
        result = {"schema_version": SCHEMA_VERSION, "progress": self.progress, "usage": self.usage}
        if self.llm_call is not None:
            result["llm_call_progress"] = self.llm_call
        return result
