"""定义在线召回的请求范围和回复可用的结果。

Conversation 用回合和输入版本指定本轮材料，重领时换用新的执行代次。
召回内部的工具记录和选材依据不传给回复模型。
"""

from dataclasses import dataclass
from enum import StrEnum

__all__ = ("RecallRequest", "RecallResult", "RecallStatus")


@dataclass(frozen=True, slots=True)
class RecallRequest:
    """指定要回复的输入，角色和对话材料由已授权的上下文读取入口确定。

    Attributes:
        conversation_id: 所属对话。
        turn_id: 待回复回合。
        input_version: 用户追加消息后旧版本失效。
        job_id: 当前回复任务标识。
        retry_count: 同一回复任务重领后递增，用于区分执行代次。
    """

    conversation_id: str
    turn_id: str
    input_version: int
    job_id: str
    retry_count: int


class RecallStatus(StrEnum):
    """回复组装时区分有效回忆、正常空选和未完成的召回。"""

    READY = "ready"
    EMPTY = "empty"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True, slots=True)
class RecallResult:
    """用召回标识重取结果，只有已完成的非空总结可以进入回复。

    Attributes:
        recall_id: 本次在线召回记录标识。
        status: 召回完成状态，取值为 ready、empty 或 incomplete。
        summary: 交付给回复模型的记忆总结正文；仅 ready 状态非空。
    """

    recall_id: str
    status: RecallStatus
    summary: str = ""

    def __post_init__(self) -> None:
        """防止未完成的总结被当作可用记忆。"""
        if not self.recall_id.strip():
            raise ValueError("缺少召回标识")
        if self.status == RecallStatus.READY:
            if not self.summary.strip():
                raise ValueError("可用的召回结果必须包含总结")
        elif self.summary:
            raise ValueError("空选或未完成时不能携带总结")
