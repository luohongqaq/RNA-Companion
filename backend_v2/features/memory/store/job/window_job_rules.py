"""为封窗触发的任务选取队首，并结束已被后窗补偿的旧任务。

扫描和领取共用相同条件。日记和事件按角色与日期排队，画像按角色排队，
范围由登记时的 target_key 决定。主题按批次创建时间排队，单独实现。
"""

from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from shared.jobs import JobEvent, Phase

from ...domain.job import MemoryTaskKind, memory_task_state_machine
from ...domain.registration import MemoryChain
from ..orm_models import MemoryJobRow, MemoryRegistrationRow
from .job_rules import MemoryJobRules


class WindowJobRules(MemoryJobRules):
    """共用封窗队列规则，子类指定任务类型和登记链。"""

    task_kind: MemoryTaskKind
    chain: MemoryChain

    @classmethod
    def claim_condition(cls, now: datetime) -> ColumnElement[bool]:
        """运行中的任务占住队首，否则按封存时间选取已到期任务。

        Args:
            now: 判断任务是否到期的时间。

        Returns:
            当前任务为同目标队首时成立的 SQL 条件。
        """
        job = aliased(MemoryJobRow)
        registration = MemoryRegistrationRow
        # 退避中的前窗允许后窗接管。已被补偿的待领任务仍需进入 can_claim 收尾。
        first_job_id = (
            select(job.job_id)
            .outerjoin(registration, and_(
                registration.window_id == job.window_id,
                registration.chain == cls.chain,
            ))
            .where(
                job.job_type == cls.task_kind,
                job.target_key == MemoryJobRow.target_key,
                (job.state == Phase.RUNNING) | (
                    (job.state == Phase.READY) & (job.available_at <= now)
                ),
            )
            .order_by(
                (job.state == Phase.RUNNING).desc(),
                func.coalesce(registration.sealed_at, job.created_at),
                job.window_id, job.created_at, job.job_id,
            )
            .limit(1)
            .correlate(MemoryJobRow)
            .scalar_subquery()
        )
        return MemoryJobRow.job_id == first_job_id

    async def can_claim(self, row: MemoryJobRow, now: datetime) -> bool:
        """领取前结束已经由其他任务补偿的窗口，不增加领取代次。

        Args:
            row: 待领取的任务。
            now: 结束旧任务的时间。

        Returns:
            本窗口尚未被覆盖时允许继续领取。
        """
        if row.completed_by is None:
            return True
        _, phase = memory_task_state_machine.next_state(
            row.job_type, row.stage, row.state, JobEvent.SUPERSEDED,
        )
        row.state = phase.value
        row.finished_at = row.updated_at = now
        return False
