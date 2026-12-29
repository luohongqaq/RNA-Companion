"""按事件发布信号登记角色的主题任务。

通知和轮询复用同一个写事务。登记不占用增量，取材留给领取策略。
只有新的发布或已完成结算的任务能触发下一次登记，避免轮询绕过退避。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import Phase

from ...domain.event.delta import EventSettlementState
from ...domain.job import MemoryTask, MemoryTaskKind
from ...domain.registration import MemoryChain, MemoryRegistration
from ..orm_models import MemoryEventDeltaRow, MemoryJobRow


class TopicTaskRegistration:
    """把同角色的多次发布合并为一次待执行的主题任务。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定仓储提供的数据库会话。

        Args:
            session: 仓储负责开启和关闭的异步数据库会话。
        """
        self._session = session

    async def list_pending_characters(self) -> tuple[str, ...]:
        """列出全部有未结算增量的角色，避免退避任务使后面的角色漏扫。

        Returns:
            去重并按标识升序排列的角色标识元组。是否可以登记由 run 判断。
        """
        delta = MemoryEventDeltaRow
        rows = await self._session.scalars(
            select(delta.character_id).where(delta.settlement_state == EventSettlementState.PENDING)
            .distinct().order_by(delta.character_id)
        )
        return tuple(rows)

    async def run(self, character_id: str, now: datetime) -> str | None:
        """登记一次发布触发的任务或已结算后的续跑任务。

        Args:
            character_id: 所属角色。
            now: 登记时间。

        Returns:
            新任务标识，无待办、重复触发或已有可执行任务时返回 None。
        """
        job, delta = MemoryJobRow, MemoryEventDeltaRow
        kind = MemoryTaskKind.CONSOLIDATE_TOPIC
        tasks = select(job.job_id).where(job.job_type == kind, job.target_key == character_id)
        active = await self._session.scalar(tasks.where(
            (job.state == Phase.RUNNING) | ((job.state == Phase.READY) & (job.available_at <= now))
        ).limit(1))
        if active is not None:
            return None

        # 最新发布代表当前积压的唤醒信号。来源窗口只供追溯，不限制取材范围。
        pending = select(delta).where(
            delta.character_id == character_id, delta.settlement_state == EventSettlementState.PENDING,
        )
        trigger = await self._session.scalar(
            pending.order_by(delta.created_at.desc(), delta.delta_id.desc()).limit(1)
        )
        if trigger is None:
            return None

        trigger_id = trigger.source_job_id
        previous = await self._session.scalar(
            select(job).where(job.job_type == kind, job.target_key == character_id, job.stage != "draft")
            .order_by(job.created_at.desc(), job.job_id.desc()).limit(1)
        )
        if previous is not None and previous.state != Phase.DONE:
            # 领取前新增的材料可能已被退避任务选中，不因晚到的通知再次登记。
            if trigger.delta_id in kind.restore_progress(previous.result_json).delta_ids:
                return None
        if await self._session.scalar(tasks.where(job.dedupe_key == trigger_id).limit(1)) is not None:
            # 新链仅在激活与结算一起提交后进入 DONE，每次成功只触发一次续跑。
            if previous is None or previous.state != Phase.DONE:
                return None
            trigger_id = f"continue:{previous.job_id}"

        task = MemoryTask.consolidate_topic(character_id=character_id, trigger_id=trigger_id)
        registration = MemoryRegistration(trigger.source_window_id, MemoryChain.TOPIC, character_id)
        self._session.add(MemoryJobRow.schedule(registration, task, now))
        await self._session.flush()
        return task.job_id
