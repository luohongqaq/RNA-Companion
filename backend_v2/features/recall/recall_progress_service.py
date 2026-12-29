"""管理单回合在线召回的进度持久化、断点恢复、跨回合工具缓存与快照引用保护。

由 `RecallService`、`MemorySelectionService` 与选材工具处理器调用，负责记录阶段推进、
每步搜索轨迹、跨回合工具命中缓存，并在回复组装阶段提供已完成的召回结果读取；
`read_earliest_pinned_snapshot_version()` 通过应用容器注入 `MemorySnapshotService`，
在不跨模块查表的前提下保护活跃召回依赖的旧快照不被清理。
"""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from contracts.recall import RecallRequest, RecallResult, RecallStatus
from shared.errors import InvalidInputError
from shared.time import BackendTime

from .branches.memory.domain.search import RecallToolCacheRecord
from .config import RecallConfig
from .domain.context import RecallExecutionContext
from .domain.execution import RecallStep
from .domain.progress import (
    RecallBranch,
    RecallBranchProgress,
    RecallTurnHistory,
    TurnRecallProgress,
)
from .domain.selection import RecallReason
from .recall_store import RecallStore


class RecallProgressService:
    """协调单回合召回进度、每步搜索轨迹、跨回合工具缓存与快照引用保护的业务服务。"""

    def __init__(self, store: RecallStore, config: RecallConfig | None = None) -> None:
        """绑定召回仓储与时间配置。

        Args:
            store: 召回进度、步骤与工具缓存表的持久化端口。
            config: 搜索思考时间与孤儿宽限期配置，省略时采用默认值。
        """
        self._store = store
        self._config = config or RecallConfig()

    async def claim_or_resume_progress(
        self,
        character_id: str,
        request: RecallRequest,
        *,
        now: datetime | None = None,
    ) -> TurnRecallProgress:
        """创建新召回或接管恢复已有召回进度。

        新建时按配置中的 `search_timeout_seconds` 计算 `search_deadline_at`；
        崩溃恢复时沿用已保存的截止时间与 `snapshot_version`，并推进 `execution_epoch`。

        Args:
            character_id: 所属角色标识。
            request: Conversation 传入的回合、输入版本及任务认领信息。
            now: 当前时间，省略时取后端当前时间。

        Returns:
            包含最新执行代次和已落库步骤的 `TurnRecallProgress`。

        Raises:
            InvalidInputError: 角色标识为空。
        """
        character_id = self._require_text(character_id, "角色标识")
        current_time = now or BackendTime.now()
        search_deadline_at = BackendTime.utc(current_time) + timedelta(
            seconds=self._config.search_timeout_seconds,
        )
        return await self._store.claim_or_resume_progress(
            character_id,
            request,
            search_deadline_at=search_deadline_at,
            now=current_time,
        )

    async def pin_snapshot_version(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        snapshot_version: int,
        now: datetime | None = None,
    ) -> None:
        """在执行代次校验下固定本回合使用的记忆目录版本。

        Args:
            recall_id: 召回标识。
            execution_epoch: 当前执行者持有的执行代次。
            snapshot_version: 从 Memory 取得的角色当前目录版本（0 表示空库）。
            now: 当前时间，省略时取后端当前时间。
        """
        await self._store.pin_snapshot_version(
            self._require_text(recall_id, "召回标识"),
            execution_epoch=execution_epoch,
            snapshot_version=snapshot_version,
            now=now or BackendTime.now(),
        )

    async def save_branch_progress(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        branch_progress: RecallBranchProgress,
        now: datetime | None = None,
    ) -> None:
        """在执行代次校验下保存单条并发选材分支的独立进度与降级状态。"""
        await self._store.save_branch_progress(
            self._require_text(recall_id, "召回标识"),
            execution_epoch=execution_epoch,
            branch_progress=branch_progress,
            now=now or BackendTime.now(),
        )

    async def save_selection_step(
        self, context: RecallExecutionContext, step: RecallStep,
        progress: RecallBranchProgress, *, now: datetime,
    ) -> None:
        """按当前执行轮次保存选材步骤及所属分支的进度。

        Args:
            context: 本次领取的召回标识和执行轮次来源。
            step: 待执行、执行完成或重放修复的步骤。
            progress: 与步骤一起提交的分支快照，分支归属由它决定。
            now: 本次保存时间。
        """
        await self.save_recall_step(
            context.recall_id, execution_epoch=context.execution_epoch,
            branch=progress.branch, step=step, branch_progress=progress, now=now,
        )

    async def save_recall_step(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        step: RecallStep,
        branch: RecallBranch = RecallBranch.MEMORY,
        branch_progress: RecallBranchProgress | None = None,
        now: datetime | None = None,
    ) -> None:
        """在执行代次校验下写入或更新召回分支的单一步骤，并可选同事务更新分支进度。

        Args:
            recall_id: 所属召回标识。
            execution_epoch: 当前执行者持有的执行代次。
            step: 本步的模型输出及工具调用执行记录。
            branch: 步骤归属的召回分支，默认长期记忆分支。
            branch_progress: 可选同事务同步保存的该分支进度信封。
            now: 当前时间，省略时取后端当前时间。
        """
        await self._store.save_recall_step(
            self._require_text(recall_id, "召回标识"),
            execution_epoch=execution_epoch,
            branch=branch,
            step=step,
            now=now or BackendTime.now(),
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
        now: datetime | None = None,
    ) -> RecallResult:
        """在执行代次校验下固化整条召回进度并释放快照版本引用。

        Args:
            recall_id: 召回标识。
            execution_epoch: 当前执行者持有的执行代次。
            result_status: 交付给回复侧的结果状态。
            reason: 召回结束原因。
            summary_text: 最终总结文本，仅 `ready` 时非空。
            error_type: 内部错误类型。
            error_message: 内部错误说明。
            now: 当前时间，省略时取后端当前时间。

        Returns:
            校验过的 `RecallResult`。
        """
        return await self._store.complete_recall_progress(
            self._require_text(recall_id, "召回标识"),
            execution_epoch=execution_epoch,
            result_status=result_status,
            reason=reason,
            summary_text=summary_text,
            error_type=error_type,
            error_message=error_message,
            now=now or BackendTime.now(),
        )

    async def cancel_recall_progress(
        self,
        recall_id: str,
        *,
        execution_epoch: int,
        reason: str = "cancelled",
        now: datetime | None = None,
    ) -> bool:
        """在当前召回协程被取消时将进度标记为已取消，立即释放快照版本引用。

        Args:
            recall_id: 召回标识。
            execution_epoch: 当前执行者持有的执行代次。
            reason: 取消原因标记。
            now: 当前时间，省略时取后端当前时间。

        Returns:
            成功由运行态转为已取消时返回 True；已结束或代次不匹配时返回 False。
        """
        return await self._store.cancel_recall_progress(
            self._require_text(recall_id, "召回标识"),
            execution_epoch=execution_epoch,
            reason=reason,
            now=now or BackendTime.now(),
        )

    async def reclaim_expired_running_recalls(self, *, now: datetime | None = None) -> int:
        """按配置的孤儿宽限期回收超期滞留的运行中召回，释放快照版本引用。

        Args:
            now: 当前时间，省略时取后端当前时间。

        Returns:
            本次回收的孤儿记录数。
        """
        return await self._store.reclaim_expired_running_recalls(
            now=now or BackendTime.now(),
            grace_period=timedelta(seconds=self._config.orphan_grace_seconds),
        )

    async def read_earliest_pinned_snapshot_version(self, character_id: str) -> int | None:
        """查询角色当前所有运行中召回依赖的最早快照版本。

        Args:
            character_id: 所属角色标识。

        Returns:
            无活跃召回时返回 None；存在初始化中或空库召回时返回 0；
            否则返回最小已固定快照版本号。
        """
        return await self._store.read_earliest_pinned_snapshot_version(
            self._require_text(character_id, "角色标识"),
        )

    async def read_recall_result(
        self,
        conversation_id: str,
        turn_id: str,
        input_version: int,
    ) -> RecallResult | None:
        """按对话回合与输入版本回取已完成的召回结果。

        Args:
            conversation_id: 所属对话标识。
            turn_id: 目标回合标识。
            input_version: 目标输入版本号。

        Returns:
            已完成时返回 `RecallResult`，否则返回 None。
        """
        return await self._store.read_recall_result(
            self._require_text(conversation_id, "对话标识"),
            self._require_text(turn_id, "回合标识"),
            input_version,
        )

    async def read_recent_turn_histories(
        self,
        conversation_id: str,
        turn_ids: Sequence[str],
        *,
        branch: RecallBranch = RecallBranch.MEMORY,
    ) -> tuple[RecallTurnHistory, ...]:
        """按历史对话回合顺序批量读取最近若干回合指定分支的召回轨迹。

        Args:
            conversation_id: 所属对话标识。
            turn_ids: 按时间顺序排列的最近已采用回合标识序列。
            branch: 需要读取轨迹的召回分支，默认长期记忆分支。

        Returns:
            历史回合召回轨迹元组。
        """
        return await self._store.read_recent_turn_histories(
            self._require_text(conversation_id, "对话标识"),
            turn_ids,
            branch=branch,
        )

    async def read_tool_cache(
        self,
        character_id: str,
        snapshot_version: int,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> RecallToolCacheRecord | None:
        """按固定快照版本与工具参数查询跨回合工具缓存。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 当前召回固定的目录快照版本号。
            tool_name: 工具名称。
            arguments: 工具调用参数字典。

        Returns:
            命中时返回 `RecallToolCacheRecord`，否则返回 None。
        """
        return await self._store.read_tool_cache(
            self._require_text(character_id, "角色标识"),
            snapshot_version,
            self._require_text(tool_name, "工具名称"),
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
        now: datetime | None = None,
    ) -> RecallToolCacheRecord:
        """写入或更新同一快照版本下的跨回合工具结果缓存。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            tool_name: 工具名称。
            arguments: 工具调用参数字典。
            payload: 不含单回合临时编号的底层工具结果。
            now: 当前时间，省略时取后端当前时间。

        Returns:
            已落库的 `RecallToolCacheRecord`。
        """
        return await self._store.save_tool_cache(
            self._require_text(character_id, "角色标识"),
            snapshot_version,
            self._require_text(tool_name, "工具名称"),
            arguments,
            payload,
            now=now or BackendTime.now(),
        )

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
        return await self._store.cleanup_tool_cache_before_version(
            self._require_text(character_id, "角色标识"),
            min_snapshot_version=min_snapshot_version,
        )

    async def list_recently_used_event_card_ids(
        self,
        character_id: str,
        *,
        since: datetime,
    ) -> frozenset[str]:
        """查询角色自指定时间以来已完成召回中选中的独立事件卡标识集合，供留存冷却防误冷。

        Args:
            character_id: 所属角色标识。
            since: 统计窗口起始时间（UTC，含该时刻）。

        Returns:
            窗口内被在线召回选中的独立事件卡标识不可变集合。
        """
        return await self._store.list_recently_used_event_card_ids(
            self._require_text(character_id, "角色标识"),
            since=since,
        )

    @staticmethod
    def _require_text(value: str, label: str) -> str:
        """校验业务标识非空并返回去除首尾空白的值。

        Args:
            value: 待校验字符串。
            label: 错误提示中的字段中文名。

        Returns:
            去除首尾空白后的非空标识。

        Raises:
            InvalidInputError: 标识为空白。
        """
        cleaned = value.strip()
        if not cleaned:
            raise InvalidInputError(f"{label}不能为空。")
        return cleaned
