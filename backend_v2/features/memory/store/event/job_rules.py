"""管理同角色同获知日事件任务的领取顺序和底稿复核。

同日多个窗口可以同时登记并按封存顺序依次执行，退避中的窗口允许后续窗口先尝试；
不同获知日之间互不阻塞，也不依赖 Topic 链状态。
"""

from datetime import datetime

from shared.errors import StoredPayloadError
from shared.jobs import JobEvent

from ...domain.event.progress import EventJobProgress
from ...domain.job import MemoryTaskKind, memory_task_state_machine
from ...domain.job_progress import MemoryJobProgress
from ...domain.registration import MemoryChain
from ..job.read_pending_windows import PendingWindowReading
from ..job.window_job_rules import WindowJobRules
from ..orm_models import MemoryJobRow
from .publish_events import EventPublication
from .read_same_day_cards import SameDayEventCardsReading


class EventJobRules(WindowJobRules):
    """按「角色 + 获知日」串行选取队首到期事件任务。"""

    task_kind = MemoryTaskKind.EXTRACT_EVENTS
    chain = MemoryChain.EVENT

    async def _matches(self, row: MemoryJobRow, progress: EventJobProgress) -> bool:
        """在当前事务核对来源窗口与全部同日正式卡。

        Args:
            row: 已核对领取代次的任务。
            progress: 带有生成快照的事件进度。

        Returns:
            生成依据仍然有效时返回 True。
        """
        source = progress.review_source
        if source is None:
            # 不带获知日的窗口级任务没有同日底稿。
            return progress.acquire_date is None and row.target_key == row.character_id
        if (source.character_id != row.character_id or source.acquire_date != progress.acquire_date
                or source.acquire_date.isoformat() != row.dedupe_key):
            raise StoredPayloadError("事件快照与登记的角色或获知日不符")
        windows = await PendingWindowReading(self._session).run(
            row.job_id, MemoryTaskKind.EXTRACT_EVENTS, MemoryChain.EVENT,
        )
        if windows != source.source_window_ids:
            return False
        # 同日增删卡、补证及淡忘属性更新都可能不改变原卡正文哈希，比较完整快照。
        current = await SameDayEventCardsReading(self._session).run(row.character_id, source.acquire_date)
        return current == source.same_day_cards

    async def prepare_progress(self, row: MemoryJobRow, progress: MemoryJobProgress) -> EventJobProgress:
        """重新领取时复核底稿，失效则用本次租约重新取材。

        Args:
            row: 领取后的事件任务。
            progress: 从任务 JSON 恢复的进度。

        Returns:
            可继续使用的原进度或已清空候选的生成进度。
        """
        if not isinstance(progress, EventJobProgress):
            raise StoredPayloadError("事件任务进度类型错误")
        if row.stage == "generate" or await self._matches(row, progress):
            return progress
        fresh = EventJobProgress(acquire_date=progress.acquire_date)
        row.stage = memory_task_state_machine.initial_stage(MemoryTaskKind.EXTRACT_EVENTS)
        row.result_json = MemoryTaskKind.EXTRACT_EVENTS.store_progress(fresh, row.result_json)
        return fresh

    async def commit_stage(self, row: MemoryJobRow, progress: MemoryJobProgress, now: datetime) -> bool:
        """在阶段提交事务内拦截过期结果，保留用量并立即重新排队。

        Args:
            row: 运行中的任务。
            progress: 本阶段产物。
            now: 重新待领的时间。

        Returns:
            允许继续提交时返回 True，已重置时返回 False。
        """
        if not isinstance(progress, EventJobProgress):
            raise StoredPayloadError("事件任务进度类型错误")
        if progress.acquire_date is not None:
            if not progress.review_source or not progress.candidates:
                raise StoredPayloadError("提交事件进度缺少生成快照")
            if row.stage != "generate" and progress.cards is None:
                raise StoredPayloadError("提交事件进度缺少审核结果")
        if row.stage == "activate" and progress.acquire_date is not None:
            valid = await EventPublication(self._session).run(row, progress, now)
        else:
            valid = await self._matches(row, progress)
        if valid:
            return True
        row.stage, phase = memory_task_state_machine.next_state(
            row.job_type, row.stage, row.state, JobEvent.SOURCE_CHANGED,
        )
        row.state = phase.value
        row.result_json = MemoryTaskKind.EXTRACT_EVENTS.store_progress(
            EventJobProgress(acquire_date=progress.acquire_date), row.result_json,
        )
        row.lease_until = None
        row.available_at = row.updated_at = now
        return False
