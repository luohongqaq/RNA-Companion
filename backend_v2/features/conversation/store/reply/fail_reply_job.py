"""执行失败时的收尾：要么排进下一次重试，要么转成终态并写事件。

执行器报告失败后，脚本在仓储事务中核对任务代次并判断是否重试。
终态失败和失败事件一起保存，提交后由执行器通知订阅者。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, JobFailure, Phase

from contracts.conversation import ConversationEventKind
from ...domain.reply_job import REPLY_RETRY, ReplyFailure, next_reply_state
from ..mappers import ConversationEventMapper
from ..orm_models import ConversationEventRow, ReplyJobRow, WindowRow, TurnRow


class ReplyJobFailure:
    """执行失败时收尾，不把任务留给租约去兜。

    还有重试机会就把任务放回待领并推迟 available_at；到上限才写终态和事件。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于登记回复失败。"""
        self._session = session

    async def run(
        self, job_id: str, retry_count: int, failure: JobFailure, now: datetime,
    ) -> ReplyFailure:
        """收尾一次失败。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的领取代次。
            failure: 本次失败的分类和诊断信息。
            now: 失败时间。

        Returns:
            收尾结果：还会重试，或者写下了一条失败事件。
        """
        found = (
            await self._session.execute(
                select(ReplyJobRow, WindowRow.conversation_id)
                .join(TurnRow, TurnRow.turn_id == ReplyJobRow.turn_id)
                .join(WindowRow, WindowRow.window_id == TurnRow.window_id)
                .where(ReplyJobRow.job_id == job_id)
            )
        ).one_or_none()
        if found is None:
            return ReplyFailure(retrying=False, event=None)
        job, conversation_id = found
        if not job.is_running_attempt(retry_count):
            # 被接管或已经作废：这次失败的执行者没有发言权。
            return ReplyFailure(retrying=False, event=None)

        job.failure_json = failure.to_json()
        job.failure_count += 1
        job.updated_at = now

        # 阶段不倒退：失败停在本阶段，重试从这一段继续，组好的输入和生成好的原文都还在。
        final = failure.is_permanent or not REPLY_RETRY.should_retry(job.failure_count)
        stage, phase = next_reply_state(
            job.stage, job.state, JobEvent.PERMANENT if final else JobEvent.FAILED,
        )
        job.stage = stage.value
        job.state = phase.value

        if phase is Phase.READY:
            # 还没到上限：放回待领，但推迟到下个时间点。
            job.available_at = now + REPLY_RETRY.retry_delay(job.failure_count)
            job.lease_until = None
            return ReplyFailure(retrying=True, event=None)

        job.lease_until = None
        job.finished_at = now
        event = ConversationEventRow.record(
            conversation_id=conversation_id,
            turn_id=job.turn_id,
            message_id=None,
            payload={
                "turn_id": job.turn_id,
                "job_id": job.job_id,
                "error": failure.error,
                "detail": failure.detail,
                "attempts": job.failure_count,
            },
            now=now,
            kind=ConversationEventKind.REPLY_FAILED,
        )
        self._session.add(event)
        await self._session.flush()
        return ReplyFailure(retrying=False, event=ConversationEventMapper.from_row(event))
