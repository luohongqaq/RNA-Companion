"""汇总封存窗口的记忆生产状态，并筛选仍需人工重试的失败任务。

由 `SQLiteMemoryStore.read_window_status()` 调用 `run()` 返回整体状态，
由 `WindowJobRetrying` 复用 `inspect()` 在同一写事务中筛选待重开任务。
"""

import json

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import WindowMemoryState
from shared.jobs import JobCandidate, Phase

from ...domain.job import MemoryTaskKind
from ..orm_models import MemoryJobRow
from ..topic.read_window_completion import WindowTopicCompletionReading


class WindowStatusReading:
    """在同一会话内检查封存窗口的各链任务和跨窗主题增量状态。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定仓储提供的会话。"""
        self._session = session

    async def run(
        self, window_id: str, kinds: frozenset[MemoryTaskKind],
    ) -> WindowMemoryState:
        """读取封存窗口的整体记忆生产状态。

        Args:
            window_id: 已封存的窗口标识。
            kinds: 运行时实际启用的任务类型。

        Returns:
            窗口整体生产状态。
        """
        state, _ = await self.inspect(window_id, kinds)
        return state

    async def inspect(
        self, window_id: str, kinds: frozenset[MemoryTaskKind],
    ) -> tuple[WindowMemoryState, list[JobCandidate]]:
        """按失败、处理中、完成的优先级汇总窗口并返回待重开的失败任务。

        Args:
            window_id: 已封存的窗口标识。
            kinds: 运行时实际启用的任务类型。

        Returns:
            `(窗口状态, 仍需人工重开的任务列表)`。
        """
        topic = MemoryTaskKind.CONSOLIDATE_TOPIC
        window_kinds = kinds - {topic}
        job = MemoryJobRow
        rows = await self._session.execute(select(
            job.job_id, job.job_type, job.character_id, job.serial_key, job.state, job.completed_by,
        ).where(job.window_id == window_id, job.job_type.in_(window_kinds)))
        missing = set(window_kinds)
        failed = []
        unfinished = False
        has_any_job = False
        publishers = set()
        character_id = None
        for row in rows:
            has_any_job = True
            missing.discard(row.job_type)
            # 一个窗口可能跨日。后窗已补写的日期或已补偿的画像窗口即使原任务失败，也算完成。
            if row.completed_by:
                if row.job_type == MemoryTaskKind.EXTRACT_EVENTS:
                    publishers.add(row.completed_by)
                    character_id = row.character_id
                continue
            unfinished = True
            if row.state == Phase.FAILED:
                failed.append(JobCandidate(job_id=row.job_id, serial_key=row.serial_key))

        # 即使另一天仍在提取，也要允许重试已经发布的日期对应的主题任务。
        if topic in kinds and character_id is not None:
            pending = await WindowTopicCompletionReading(self._session).pending_delta_ids(window_id, publishers)
            if pending:
                unfinished = True
                failed.extend(await self._failed_topics(character_id, pending))
        if failed:
            return WindowMemoryState.FAILED, failed
        # 未启用任何生产链，或旧迁移窗口没有任何任务行时，不再误报为“整理中”。
        if not window_kinds or (missing and not has_any_job):
            return WindowMemoryState.NONE, []
        if missing or unfinished:
            return WindowMemoryState.PROCESSING, []
        return WindowMemoryState.DONE, []

    async def _failed_topics(self, character_id: str, pending: set[str]) -> list[JobCandidate]:
        """按增量归属排除已被其他批次接管的失败任务。

        Args:
            character_id: 发布事件的角色。
            pending: 本窗尚未结算的增量标识。

        Returns:
            每条增量优先交给在途任务，其次只重开最近一次失败的批次。
        """
        job = MemoryJobRow
        topic = MemoryTaskKind.CONSOLIDATE_TOPIC
        # 只传回领取时固定的增量编号。旧版任务直接把清单保存在 JSON 根节点。
        delta_ids = func.coalesce(
            func.json_extract(job.result_json, "$.progress.delta_ids"),
            func.json_extract(job.result_json, "$.delta_ids"),
            "[]",
        )
        rows = await self._session.execute(select(
            job.job_id, job.serial_key, job.state, delta_ids.label("delta_ids"),
        ).where(
            job.character_id == character_id, job.job_type == topic,
            job.state.in_((Phase.READY, Phase.RUNNING, Phase.FAILED)),
        ).order_by((job.state == Phase.FAILED), job.created_at.desc(), job.job_id.desc()))
        remaining = pending.copy()
        failed = []
        for row in rows:
            batch = json.loads(row.delta_ids)
            if remaining.isdisjoint(batch):
                continue
            remaining.difference_update(batch)
            if row.state == Phase.FAILED:
                failed.append(JobCandidate(job_id=row.job_id, serial_key=row.serial_key))
            if not remaining:
                break
        return failed
