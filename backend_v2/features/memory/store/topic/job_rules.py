"""管理同角色 Topic 批次任务的领取顺序与并发控制。

同角色同时最多只有一个 Topic 批次处于运行态，不同角色之间完全并行。
新任务可接管退避任务尚未结算的材料。领取时重新选卡，生成后复用有效快照。
"""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from shared.errors import StoredPayloadError
from shared.jobs import JobEvent, Phase

from ...domain.event.delta import EventSettlementState
from ...domain.job import MemoryTaskKind, memory_task_state_machine
from ...domain.job_progress import MemoryJobProgress
from ...domain.topic.progress import TopicJobProgress
from ..job.job_rules import MemoryJobRules
from ..orm_models import MemoryEventDeltaRow, MemoryJobRow
from .publish_topics import TopicPublication


# 每批最多主动选取 5 张有待处理增量的不同事件卡，同卡多条增量只占一个名额。
# 取材时另行召回的历史暂存卡不占名额。模型可以一并采用它们，实际整合可超过 5 张。
MAX_BATCH_EVENT_CARDS = 5


class TopicJobRules(MemoryJobRules):
    """按角色串行选取队首到期的 Topic 批次任务，退避中的批次让行。"""

    @staticmethod
    def claim_condition(now: datetime) -> ColumnElement[bool]:
        """选出同角色运行中或已到期的队首 Topic 批次，不同角色互不阻塞。

        Args:
            now: 判断任务是否到期的时间。

        Returns:
            当前任务是该角色队首时成立的 SQL 条件。
        """
        job = aliased(MemoryJobRow)
        first = (
            select(job.job_id)
            .where(
                job.job_type == MemoryTaskKind.CONSOLIDATE_TOPIC,
                job.target_key == MemoryJobRow.target_key,
                (job.state == Phase.RUNNING) | (
                    (job.state == Phase.READY) & (job.available_at <= now)
                ),
            )
            .order_by(
                (job.state == Phase.RUNNING).desc(),
                job.created_at,
                job.job_id,
            )
            .limit(1)
            .correlate(MemoryJobRow)
            .scalar_subquery()
        )
        return MemoryJobRow.job_id == first

    async def can_claim(self, row: MemoryJobRow, now: datetime) -> bool:
        """结束已经由其他任务处理完的待领任务。

        Args:
            row: 已到期的任务。
            now: 本次领取时间。

        Returns:
            角色仍有待处理增量时返回 True。
        """
        delta = MemoryEventDeltaRow
        remaining = select(delta.delta_id).where(
            delta.character_id == row.character_id, delta.settlement_state == EventSettlementState.PENDING,
        )
        # 旧任务的材料已全部结算时，即使又来了其他卡，也由新任务接手。
        if row.attempt:
            await self._session.refresh(row, ["result_json"])
            saved = MemoryTaskKind.CONSOLIDATE_TOPIC.restore_progress(row.result_json)
            if saved.delta_ids:
                remaining = remaining.where(delta.delta_id.in_(saved.delta_ids))
        if await self._session.scalar(remaining.limit(1)) is not None:
            return True
        _, phase = memory_task_state_machine.next_state(row.job_type, row.stage, row.state, JobEvent.SUPERSEDED)
        row.state = phase.value
        row.finished_at = row.updated_at = now
        return False

    async def prepare_progress(self, row: MemoryJobRow, progress: MemoryJobProgress) -> TopicJobProgress:
        """在领取事务内按最早增量选卡，合并同卡的全部待处理变化。

        Args:
            row: 已取得角色执行权的任务。
            progress: 已保存的阶段进度。

        Returns:
            本次生成的取材清单，或仍可继续的草稿快照。
        """
        if not isinstance(progress, TopicJobProgress):
            raise StoredPayloadError("主题任务进度类型错误")
        delta = MemoryEventDeltaRow
        pending = select(delta.delta_id, delta.card_id).where(
            delta.character_id == row.character_id, delta.settlement_state == EventSettlementState.PENDING,
        ).order_by(delta.created_at, delta.delta_id)
        # 返工和输出纠错必须沿用同一套编号。发生部分接管时才重新取材。
        restoring = row.stage != "generate" or progress.review_feedback or (row.result_json or {}).get("llm_call_progress")
        if restoring and progress.delta_ids:
            # 只要原清单中有增量被接管结算，就不能沿用原候选。
            remaining = await self._session.scalars(pending.where(delta.delta_id.in_(progress.delta_ids)))
            # 只核对原批次。退避期间新到的增量留给下一批，不改变已经生成的候选和编号。
            if tuple(remaining) == progress.delta_ids:
                return progress

        # 首次取材或原批次已被部分接管时，重新选卡并清除旧请求，避免重复处理已结算的增量。
        cards = []
        delta_ids = []
        for delta_id, card_id in await self._session.execute(pending):
            if card_id not in cards:
                # 满额后仍要继续扫描，收齐已入选卡片排在后面的增量。
                if len(cards) == MAX_BATCH_EVENT_CARDS:
                    continue
                cards.append(card_id)
            delta_ids.append(delta_id)
        fresh = TopicJobProgress(delta_ids=tuple(delta_ids), card_ids=tuple(cards))
        kind = MemoryTaskKind.CONSOLIDATE_TOPIC
        row.stage = memory_task_state_machine.initial_stage(kind)
        row.result_json = kind.store_progress(fresh, row.result_json)
        return fresh

    async def commit_stage(self, row: MemoryJobRow, progress: MemoryJobProgress, now: datetime) -> bool:
        """核对取材范围，在激活事务中发布并结算增量。

        Args:
            row: 已核对租约的运行中任务。
            progress: 阶段返回的主题进度。
            now: 本次提交时间。

        Returns:
            清单一致时允许推进阶段。

        Raises:
            StoredPayloadError: 取材范围变化、审核未覆盖全部增量或结算发生冲突。
        """
        saved = MemoryTaskKind.CONSOLIDATE_TOPIC.restore_progress(row.result_json)
        if not isinstance(progress, TopicJobProgress) or (
            progress.delta_ids != saved.delta_ids or progress.card_ids != saved.card_ids
        ):
            raise StoredPayloadError("主题阶段提交的取材范围与领取记录不符")
        if row.stage == "generate" and progress.assessed_delta_ids:
            raise StoredPayloadError("主题生成阶段不能代替审核确认结算")
        if row.stage in ("segment", "index", "activate") and progress.assessed_delta_ids != saved.assessed_delta_ids:
            raise StoredPayloadError("后续阶段不能修改主题审核结论")
        if row.stage != "activate":
            return True

        if saved.applications != progress.applications:
            raise StoredPayloadError("激活申请与已索引版本不一致")
        if saved.review_source and saved.review_source.card_revisions:
            if await TopicPublication(self._session).run(row, saved, now):
                return True
            # 在模型调用期间有更新，废弃本次未激活的候选，释放租约等下一次取材。
            row.stage, phase = memory_task_state_machine.next_state(
                row.job_type, row.stage, row.state, JobEvent.SOURCE_CHANGED,
            )
            row.state = phase.value
            row.lease_until = None
            row.available_at = row.updated_at = now
            row.result_json = MemoryTaskKind.CONSOLIDATE_TOPIC.store_progress(TopicJobProgress(), row.result_json)
            return False

        # 旧版仅暂存的快照没有正式卡基线，不允许用它发布正文。
        if saved.applications:
            raise StoredPayloadError("主题发布缺少卡片基线")
        if not progress.delta_ids or sorted(progress.assessed_delta_ids) != sorted(progress.delta_ids):
            raise StoredPayloadError("主题激活缺少完整的增量结算结果")
        delta = MemoryEventDeltaRow
        settled = await self._session.execute(
            update(delta).where(
                delta.character_id == row.character_id,
                delta.delta_id.in_(progress.delta_ids),
                delta.card_id.in_(progress.card_ids),
                delta.settlement_state == EventSettlementState.PENDING,
            ).values(settlement_state=EventSettlementState.ASSESSED, settled_at=now)
        )
        if settled.rowcount != len(progress.delta_ids):
            raise StoredPayloadError("主题增量已变化，不能重复结算")
        return True
