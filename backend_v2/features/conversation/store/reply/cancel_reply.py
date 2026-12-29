"""取消当前回合还没落地的回复。

回复任务仓储在同一事务内取消任务并写入事件。没有可取消任务时返回空值，
消息服务在提交后根据事件决定是否通知订阅者。
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import LIVE_JOB_STATES, JobEvent

from contracts.conversation import ConversationEvent, ConversationEventKind
from ...domain.reply_job import next_reply_state
from ..mappers import ConversationEventMapper
from ..orm_models import ConversationEventRow
from .read_reply_status import ReplyStatusReading


class ReplyCancellation:
    """把一个回合上还没落地的回复取消掉，并写一条事件。

    只取消"当前回合"的那条：已完成的回复不能被回滚，作废的任务本来也不用取消。

    Args:
        session: 已开启的事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于取消回复并记录事件。"""
        self._session = session

    async def run(self, conversation_id: str, now: datetime, job_id: str | None = None) -> ConversationEvent | None:
        """取消当前回合里待领或执行中的任务。

        Args:
            conversation_id: 对话标识。
            now: 取消时间。
            job_id: 页面看到的任务标识，旧调用方可省略。

        Returns:
            写下的事件；没有可取消的任务时返回 None。

        Raises:
            NotFoundError: 对话不存在。
        """
        job = await ReplyStatusReading(self._session).current_job(conversation_id)
        if job is None or job.state not in LIVE_JOB_STATES:
            return None
        if job_id is not None and job.job_id != job_id:
            return None

        # 写成终态，执行者的下一次续租就会失败，生成随即被取消。
        stage, phase = next_reply_state(job.stage, job.state, JobEvent.CANCELLED)
        job.stage = stage.value
        job.state = phase.value
        job.lease_until = None
        job.finished_at = now
        job.updated_at = now

        event = ConversationEventRow.record(
            conversation_id=conversation_id,
            turn_id=job.turn_id,
            message_id=None,
            payload={"turn_id": job.turn_id, "job_id": job.job_id, "reason": "user_cancelled"},
            now=now,
            kind=ConversationEventKind.REPLY_CANCELLED,
        )
        self._session.add(event)
        await self._session.flush()
        return ConversationEventMapper.from_row(event)
