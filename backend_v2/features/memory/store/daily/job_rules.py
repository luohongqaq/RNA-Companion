"""管理同日日记的领取、候选恢复和阶段提交规则。

扫描和写入租约共用队首条件。领取时先结束已经补写的任务，
恢复候选时再核对正式底稿。发布日记、标记窗口和完成任务共用写事务。
"""

from datetime import datetime

from shared.errors import StoredPayloadError
from shared.jobs import JobEvent

from ...domain.daily.progress import DailyJobProgress
from ...domain.job import MemoryTaskKind, memory_task_state_machine
from ...domain.job_progress import MemoryJobProgress
from ...domain.registration import MemoryChain
from ..job.window_job_rules import WindowJobRules
from ..orm_models import MemoryJobRow
from .daily_base_checker import DailyBaseChecker
from .publish_daily import DailyPublication


class DailyJobRules(WindowJobRules):
    """串行处理同角色同日的到期窗口，防止过期候选覆盖正式日记。"""

    task_kind = MemoryTaskKind.CREATE_DAILY
    chain = MemoryChain.DAILY

    async def prepare_progress(
        self, row: MemoryJobRow, progress: MemoryJobProgress,
    ) -> DailyJobProgress:
        """恢复日记进度前复核正式底稿版本。

        Args:
            row: 本次已领取的日记任务。
            progress: 已从数据库恢复的进度。

        Returns:
            可继续执行的进度。底稿变化时退回生成阶段并保留历史用量。

        Raises:
            StoredPayloadError: 进度类型与日记任务不匹配。
        """
        if not isinstance(progress, DailyJobProgress):
            raise StoredPayloadError("日记任务进度类型错误")
        if row.stage == "generate":
            return progress
        # 空续写在发布时被拒绝。人工重开后必须重新取材，重复发布同一候选无法恢复。
        empty_continuation = (
            row.stage == "publish" and progress.base_daily_ref is not None
            and not progress.get_candidate().has_entries()
        )
        if not empty_continuation and await DailyBaseChecker(self._session).matches(row.character_id, progress):
            return progress
        kind = MemoryTaskKind.CREATE_DAILY
        fresh_progress = DailyJobProgress(progress.memory_date)
        row.stage = memory_task_state_machine.initial_stage(kind)
        row.result_json = kind.store_progress(fresh_progress, row.result_json)
        return fresh_progress

    async def commit_stage(
        self, row: MemoryJobRow, progress: MemoryJobProgress, now: datetime,
    ) -> bool:
        """生成后核对底稿，发布时复核并写入正式日记。

        Args:
            row: 正在提交阶段的日记任务。
            progress: 当前阶段产出的进度。
            now: 发布时间或重新待领时间。

        Returns:
            可以推进时返回 True，来源变化并已退回生成阶段时返回 False。
        """
        if row.stage not in ("generate", "revise", "publish"):
            return True
        if not isinstance(progress, DailyJobProgress):
            raise StoredPayloadError("日记任务进度类型错误")

        # 生成和修改后提前发现冲突，发布时防止审核期间的编辑被覆盖。
        if row.stage in ("generate", "revise"):
            valid = await DailyBaseChecker(self._session).matches(row.character_id, progress)
        else:
            valid = await DailyPublication(self._session).run(row, progress, now)
        if valid:
            return True

        # 来源变化时丢弃候选并保留用量，让下次领取从最新底稿重新生成。
        row.stage, phase = memory_task_state_machine.next_state(
            row.job_type, row.stage, row.state, JobEvent.SOURCE_CHANGED,
        )
        row.state = phase.value
        row.result_json = MemoryTaskKind.CREATE_DAILY.store_progress(
            DailyJobProgress(progress.memory_date), row.result_json,
        )
        row.lease_until = None
        row.available_at = row.updated_at = now
        return False
