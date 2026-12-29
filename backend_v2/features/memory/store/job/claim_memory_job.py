"""领取一条记忆任务并盖上租约。

领取在写事务里完成。公共流程核对到期时间、写入租约和恢复进度，
各任务的附加条件与恢复规则交给对应的领取策略。
"""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from shared.jobs import Lease, Phase

from ...domain.job import ClaimedMemoryJob, MemoryTaskKind
from ...domain.llm_progress import LlmCallProgress
from .job_rules_registry import build_job_rules
from ..orm_models import MemoryJobRow


class MemoryJobClaiming:
    """把一条待领任务改成执行中。

    Args:
        session: 已开启的写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入检查领取条件并写入租约的事务。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session
        self._job_rules = build_job_rules(session)

    async def run(
        self, job_id: str, kinds: frozenset[MemoryTaskKind], now: datetime, lease: Lease,
    ) -> ClaimedMemoryJob | None:
        """领取一条任务。

        Args:
            job_id: 任务标识。
            kinds: 已启用的任务类型。
            now: 领取时间。
            lease: 这次领取的租约参数。

        Returns:
            领取成功时返回执行需要的数据；领不到时返回 None。
        """

        # 候选入队后状态可能已变，领取时重新检查任务类型、运行状态和可领取时间。
        row = (
            await self._session.execute(
                select(MemoryJobRow).options(
                    defer(MemoryJobRow.result_json), defer(MemoryJobRow.failure_json),
                ).where(
                    MemoryJobRow.job_id == job_id,
                    MemoryJobRow.job_type.in_(kinds),
                )
            )
        ).scalar_one_or_none()
        if row is None or row.state != Phase.READY or row.available_at > now:
            return None

        kind = MemoryTaskKind(row.job_type)
        job_rules = self._job_rules[kind]
        if not await job_rules.can_claim(row, now):
            return None

        # 主动通知可能绕过扫描，写入租约时再次核对同一份条件。
        attempt = row.attempt + 1
        result = await self._session.execute(
            update(MemoryJobRow)
            .where(
                MemoryJobRow.job_id == job_id,
                MemoryJobRow.state == Phase.READY,
                MemoryJobRow.available_at <= now,
                job_rules.claim_condition(now),
            )
            .values(
                state=Phase.RUNNING,
                lease_until=lease.deadline(now),
                attempt=MemoryJobRow.attempt + 1,
                updated_at=now,
            )
        )
        if result.rowcount == 0:
            return None

        # 恢复失败将随整个领取事务回滚。
        await self._session.refresh(row, ["result_json"])
        progress = kind.restore_progress(row.result_json)
        progress = await job_rules.prepare_progress(row, progress)
        # 底稿变化会让领取策略丢弃旧快照，因此在策略执行后读取。
        saved = (row.result_json or {}).get("llm_call_progress")
        return ClaimedMemoryJob(
            job_id, kind, row.character_id, row.window_id, row.stage, attempt, progress,
            llm_call_progress=LlmCallProgress.from_json(saved) if saved is not None else None,
        )
