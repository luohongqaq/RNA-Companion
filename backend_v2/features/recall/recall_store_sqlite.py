"""以 SQLite 实现在线记忆召回进度与跨回合工具缓存的持久化仓储。

负责管理异步数据库会话与事务边界，将具体读写委托给 `features/recall/store/`
中的单一职责事务脚本。外部调用方只应通过 `RecallProgressService` 访问。
"""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from contracts.recall import RecallRequest, RecallResult, RecallStatus
from infrastructure.sqlite import SQLiteDatabase

from .branches.memory.domain.search import RecallToolCacheRecord
from .domain.execution import RecallStep
from .domain.progress import (
    RecallBranch,
    RecallBranchProgress,
    RecallTurnHistory,
    TurnRecallProgress,
)
from .domain.selection import RecallReason
from .recall_store import RecallStore
from .store.cancel_recall_progress import RunningRecallCancellation
from .store.claim_or_resume_progress import TurnRecallProgressClaiming
from .store.cleanup_expired_tool_cache import ExpiredToolCacheCleanup
from .store.complete_progress import TurnRecallProgressCompletion
from .store.list_recently_used_event_cards import RecentlyUsedEventCardsListing
from .store.pin_snapshot_version import SnapshotVersionPinning
from .store.read_earliest_pinned_version import EarliestPinnedVersionReading
from .store.read_recall_result import RecallResultReading
from .store.read_recent_turn_histories import RecentTurnHistoriesReading
from .store.read_tool_cache import RecallToolCacheReading
from .store.reclaim_expired_recalls import ExpiredRunningRecallReclamation
from .store.save_branch_progress import RecallBranchProgressSaving
from .store.save_recall_step import RecallStepSaving
from .store.save_tool_cache import RecallToolCacheSaving


class SQLiteRecallStore(RecallStore):
    """基于 SQLite 的在线记忆召回仓储实现。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        """绑定应用管理的 SQLite 数据库实例。

        Args:
            database: 已完成表迁移的 SQLite 数据库实例。
        """
        self._database = database

    async def claim_or_resume_progress(
        self,
        character_id: str,
        request: RecallRequest,
        *,
        search_deadline_at: datetime,
        now: datetime,
    ) -> TurnRecallProgress:
        """在单个写事务内创建或接管恢复某回合的召回进度。

        Args:
            character_id: 所属角色标识。
            request: 回合、输入版本与任务认领信息。
            search_deadline_at: 新建记录时的搜索截止时间。
            now: 当前 UTC 时间。

        Returns:
            最新的单回合召回进度对象。
        """
        async with self._database.transaction() as session:
            return await TurnRecallProgressClaiming(session).run(
                character_id,
                request,
                search_deadline_at=search_deadline_at,
                now=now,
            )

    async def pin_snapshot_version(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        snapshot_version: int,
        now: datetime,
    ) -> None:
        """在单个写事务内按代次条件固定快照版本。

        Args:
            recall_id: 召回标识。
            execution_epoch: 当前执行代次。
            snapshot_version: 角色当前目录版本。
            now: 当前 UTC 时间。
        """
        async with self._database.transaction() as session:
            await SnapshotVersionPinning(session).run(
                recall_id,
                execution_epoch=execution_epoch,
                snapshot_version=snapshot_version,
                now=now,
            )

    async def save_branch_progress(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        branch_progress: RecallBranchProgress,
        now: datetime,
    ) -> None:
        """在单个写事务内校验主表代次并写入或更新指定分支进度。"""
        async with self._database.transaction() as session:
            await RecallBranchProgressSaving(session).run(
                recall_id,
                execution_epoch=execution_epoch,
                branch_progress=branch_progress,
                now=now,
            )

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
        """在单个写事务内校验主表代次并写入或更新步骤行及可选分支进度。

        Args:
            recall_id: 所属召回标识。
            execution_epoch: 当前执行代次。
            branch: 步骤归属的召回分支。
            step: 本步的模型输出及工具调用执行记录。
            now: 当前 UTC 时间。
            branch_progress: 可选同事务同步保存的该分支进度信封。
        """
        async with self._database.transaction() as session:
            await RecallStepSaving(session).run(
                recall_id,
                execution_epoch=execution_epoch,
                branch=branch,
                step=step,
                now=now,
                branch_progress=branch_progress,
            )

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
        """在单个写事务内固化召回最终结果并释放快照引用。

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
        async with self._database.transaction() as session:
            return await TurnRecallProgressCompletion(session).run(
                recall_id,
                execution_epoch=execution_epoch,
                result_status=result_status,
                reason=reason,
                summary_text=summary_text,
                error_type=error_type,
                error_message=error_message,
                now=now,
            )

    async def cancel_recall_progress(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        reason: str = "cancelled",
        now: datetime,
    ) -> bool:
        """在单个写事务内取消当前执行代次持有的运行中召回。

        Args:
            recall_id: 召回标识。
            execution_epoch: 当前执行代次。
            reason: 取消原因标记。
            now: 当前 UTC 时间。

        Returns:
            成功转为已取消时返回 True；已结束或代次不匹配时返回 False。
        """
        async with self._database.transaction() as session:
            return await RunningRecallCancellation(session).run(
                recall_id,
                execution_epoch=execution_epoch,
                reason=reason,
                now=now,
            )

    async def reclaim_expired_running_recalls(
        self,
        *,
        now: datetime,
        grace_period: timedelta,
    ) -> int:
        """在单个写事务内回收超期滞留的孤儿运行中召回。

        Args:
            now: 当前 UTC 时间。
            grace_period: 搜索截止时间之后的额外宽限时长。

        Returns:
            本次回收的孤儿记录数。
        """
        async with self._database.transaction() as session:
            return await ExpiredRunningRecallReclamation(session).run(
                now=now,
                grace_period=grace_period,
            )

    async def read_earliest_pinned_snapshot_version(self, character_id: str) -> int | None:
        """在只读会话内查询角色所有运行中召回依赖的最早快照版本。

        Args:
            character_id: 所属角色标识。

        Returns:
            无活跃召回时返回 None；初始化中或空库召回返回 0；否则返回最小已固定版本号。
        """
        async with self._database.db_session() as session:
            return await EarliestPinnedVersionReading(session).run(character_id)

    async def read_recall_result(
        self,
        conversation_id: str,
        turn_id: str,
        input_version: int,
    ) -> RecallResult | None:
        """在只读会话内按回合与输入版本回取已完成的召回结果。

        Args:
            conversation_id: 所属对话标识。
            turn_id: 目标回合标识。
            input_version: 目标输入版本号。

        Returns:
            已完成时返回 `RecallResult`，否则返回 None。
        """
        async with self._database.db_session() as session:
            return await RecallResultReading(session).run(conversation_id, turn_id, input_version)

    async def list_recently_used_event_card_ids(
        self,
        character_id: str,
        *,
        since: datetime,
    ) -> frozenset[str]:
        """在只读会话内查询角色自指定时间以来已完成召回中选中的独立事件卡标识集合。

        Args:
            character_id: 所属角色标识。
            since: 统计窗口起始时间（UTC，含该时刻）。

        Returns:
            窗口内被在线召回选中的独立事件卡标识不可变集合。
        """
        async with self._database.db_session() as session:
            return await RecentlyUsedEventCardsListing(session).run(
                character_id, since=since,
            )

    async def read_recent_turn_histories(
        self,
        conversation_id: str,
        turn_ids: Sequence[str],
        *,
        branch: RecallBranch = RecallBranch.MEMORY,
    ) -> tuple[RecallTurnHistory, ...]:
        """在只读会话内批量读取最近历史回合指定分支的召回轨迹。

        Args:
            conversation_id: 所属对话标识。
            turn_ids: 按时间顺序排列的最近已采用回合标识序列。
            branch: 需要读取轨迹的召回分支，默认长期记忆分支。

        Returns:
            历史回合召回轨迹元组。
        """
        async with self._database.db_session() as session:
            return await RecentTurnHistoriesReading(session).run(
                conversation_id, turn_ids, branch=branch,
            )

    async def read_tool_cache(
        self,
        character_id: str,
        snapshot_version: int,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> RecallToolCacheRecord | None:
        """在只读会话内按固定快照版本与工具参数查询跨回合缓存。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 当前召回固定的目录快照版本号。
            tool_name: 工具名称。
            arguments: 工具调用参数字典。

        Returns:
            命中时返回 `RecallToolCacheRecord`，否则返回 None。
        """
        async with self._database.db_session() as session:
            return await RecallToolCacheReading(session).run(
                character_id,
                snapshot_version,
                tool_name,
                arguments,
            )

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
        """在单个写事务内保存同一快照版本下的跨回合工具缓存。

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
        async with self._database.transaction() as session:
            return await RecallToolCacheSaving(session).run(
                character_id,
                snapshot_version,
                tool_name,
                arguments,
                payload,
                now=now,
            )

    async def cleanup_tool_cache_before_version(
        self,
        character_id: str,
        *,
        min_snapshot_version: int,
    ) -> int:
        """在单个写事务内清理角色低于指定快照版本的旧工具缓存。

        Args:
            character_id: 所属角色标识。
            min_snapshot_version: 需保留的最小快照版本号。

        Returns:
            本次删除的缓存行数。
        """
        async with self._database.transaction() as session:
            return await ExpiredToolCacheCleanup(session).run(
                character_id,
                min_snapshot_version=min_snapshot_version,
            )
