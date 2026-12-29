"""定义在线记忆召回进度与跨回合工具缓存的持久化端口。

由 `RecallProgressService` 调用，`SQLiteRecallStore` 提供具体实现。
每个持久化方法对应一笔独立短事务，模型调用与检索期间不持有数据库写锁。
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from contracts.recall import RecallRequest, RecallResult, RecallStatus

from .branches.memory.domain.search import RecallToolCacheRecord
from .domain.execution import RecallStep
from .domain.progress import (
    RecallBranch,
    RecallBranchProgress,
    RecallTurnHistory,
    TurnRecallProgress,
)
from .domain.selection import RecallReason


class RecallStore(ABC):
    """在线记忆召回主进度、每步搜索轨迹、跨回合工具缓存与快照引用保护的仓储端口。"""

    @abstractmethod
    async def claim_or_resume_progress(
        self,
        character_id: str,
        request: RecallRequest,
        *,
        search_deadline_at: datetime,
        now: datetime,
    ) -> TurnRecallProgress:
        """创建新召回或接管恢复已有召回进度。

        Args:
            character_id: 所属角色标识。
            request: 回合、输入版本与任务认领信息。
            search_deadline_at: 新建记录时的搜索截止时间。
            now: 当前 UTC 时间。

        Returns:
            最新的单回合召回进度对象。
        """

    @abstractmethod
    async def pin_snapshot_version(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        snapshot_version: int,
        now: datetime,
    ) -> None:
        """在执行代次校验下固定本回合使用的记忆目录版本。

        Args:
            recall_id: 召回标识。
            execution_epoch: 当前执行代次。
            snapshot_version: 角色当前目录版本（0 表示空库）。
            now: 当前 UTC 时间。
        """

    @abstractmethod
    async def save_branch_progress(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        branch_progress: RecallBranchProgress,
        now: datetime,
    ) -> None:
        """在执行代次校验下保存或更新单条并发选材分支的独立进度。

        Args:
            recall_id: 所属召回标识。
            execution_epoch: 当前执行代次。
            branch_progress: 待落库的单分支进度信封。
            now: 当前 UTC 时间。
        """

    @abstractmethod
    async def save_recall_step(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        branch: RecallBranch,
        step: RecallStep,
        now: datetime,
        branch_progress: RecallBranchProgress | None = None,
    ) -> None:
        """在执行代次校验下写入或更新召回分支的单一步骤，并可选同事务更新分支进度。

        Args:
            recall_id: 所属召回标识。
            execution_epoch: 当前执行代次。
            branch: 步骤归属的召回分支。
            step: 本步的模型输出及工具调用执行记录。
            now: 当前 UTC 时间。
            branch_progress: 可选同事务同步保存的该分支进度信封。
        """

    @abstractmethod
    async def complete_recall_progress(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        result_status: RecallStatus,
        reason: RecallReason,
        summary_text: str = "",
        error_type: str | None = None,
        error_message: str | None = None,
        now: datetime,
    ) -> RecallResult:
        """在执行代次校验下固化召回结果并释放快照版本引用。

        Args:
            recall_id: 召回标识。
            execution_epoch: 当前执行代次。
            result_status: 交付给回复侧的状态。
            reason: 召回结束原因。
            summary_text: 最终总结文本。
            error_type: 内部错误类型。
            error_message: 内部错误说明。
            now: 当前 UTC 时间。

        Returns:
            校验过的 `RecallResult`。
        """

    @abstractmethod
    async def cancel_recall_progress(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        reason: str = "cancelled",
        now: datetime,
    ) -> bool:
        """按召回标识与执行代次取消正在运行的召回，立即释放快照引用。

        Args:
            recall_id: 召回标识。
            execution_epoch: 当前执行代次。
            reason: 取消原因标记。
            now: 当前 UTC 时间。

        Returns:
            成功由运行态转为已取消时返回 True；已结束或代次不匹配时返回 False。
        """

    @abstractmethod
    async def reclaim_expired_running_recalls(
        self,
        *,
        now: datetime,
        grace_period: timedelta,
    ) -> int:
        """回收超过搜索截止时间加宽限期仍滞留运行态的孤儿记录。

        Args:
            now: 当前 UTC 时间。
            grace_period: 截止时间之后的额外宽限时长。

        Returns:
            本次回收的孤儿记录数。
        """

    @abstractmethod
    async def read_earliest_pinned_snapshot_version(self, character_id: str) -> int | None:
        """查询角色所有运行中召回依赖的最早快照版本。

        Args:
            character_id: 所属角色标识。

        Returns:
            无活跃召回时返回 None；存在未固定版本或空库召回时返回 0；
            否则返回最小已固定快照版本号。
        """

    @abstractmethod
    async def read_recall_result(
        self,
        conversation_id: str,
        turn_id: str,
        input_version: int,
    ) -> RecallResult | None:
        """按对话回合与输入版本只读回取已完成召回的最终结果。

        Args:
            conversation_id: 所属对话标识。
            turn_id: 目标回合标识。
            input_version: 目标输入版本号。

        Returns:
            已完成时返回 `RecallResult`，否则返回 None。
        """

    @abstractmethod
    async def read_recent_turn_histories(
        self,
        conversation_id: str,
        turn_ids: Sequence[str],
        *,
        branch: RecallBranch = RecallBranch.MEMORY,
    ) -> tuple[RecallTurnHistory, ...]:
        """按历史回合顺序批量读取对应回合指定分支的召回过程摘要。

        Args:
            conversation_id: 所属对话标识。
            turn_ids: 按时间顺序排列的最近已采用回合标识序列。
            branch: 需要读取轨迹的召回分支，默认长期记忆分支。

        Returns:
            历史回合召回轨迹元组。
        """

    @abstractmethod
    async def read_tool_cache(
        self,
        character_id: str,
        snapshot_version: int,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> RecallToolCacheRecord | None:
        """按角色、快照版本、工具名与参数读取跨回合工具结果缓存。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 当前召回固定的目录快照版本号。
            tool_name: 工具名称。
            arguments: 工具调用参数字典。

        Returns:
            命中时返回 `RecallToolCacheRecord`，否则返回 None。
        """

    @abstractmethod
    async def save_tool_cache(
        self,
        character_id: str,
        snapshot_version: int,
        tool_name: str,
        arguments: Mapping[str, Any],
        payload: Mapping[str, Any],
        *,
        now: datetime,
    ) -> RecallToolCacheRecord:
        """写入或更新同一快照版本下的跨回合工具结果缓存。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            tool_name: 工具名称。
            arguments: 工具调用参数字典。
            payload: 不含单回合临时编号的底层工具结果。
            now: 当前 UTC 时间。

        Returns:
            已落库的 `RecallToolCacheRecord`。
        """

    @abstractmethod
    async def cleanup_tool_cache_before_version(
        self,
        character_id: str,
        *,
        min_snapshot_version: int,
    ) -> int:
        """清理角色低于指定快照版本号的历史工具缓存。

        Args:
            character_id: 所属角色标识。
            min_snapshot_version: 需保留的最小快照版本号。

        Returns:
            本次删除的缓存行数。
        """

    @abstractmethod
    async def list_recently_used_event_card_ids(
        self,
        character_id: str,
        *,
        since: datetime,
    ) -> frozenset[str]:
        """查询角色自指定时间以来已完成召回中选中的独立事件卡标识集合。

        Args:
            character_id: 所属角色标识。
            since: 统计窗口起始时间（UTC，含该时刻）。

        Returns:
            窗口内被在线召回选中的独立事件卡标识不可变集合。
        """
