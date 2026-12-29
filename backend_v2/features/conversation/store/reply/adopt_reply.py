"""采用一条回复：写消息、结束回合、收尾任务、写事件。

回复执行器提交候选回复时，脚本核对领取代次和回合输入版本，防止旧结果覆盖新输入。
消息、回合、任务和事件随仓储事务一起提交。已完成的任务复用采用结果，避免重复写入。
"""

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, Phase

from ...domain.reply_job import AdoptedReply, ClaimedReplyJob, ReplyStage, next_reply_state
from ..orm_models import ConversationEventRow, MessageRow, ReplyJobRow, TurnRow


class ReplyAdoption:
    """把一份草稿写进对话。

    四件事在同一笔事务里的原因：提交之后要么全在、要么全不在。事件也在里面，
    所以进程在提交之后立刻退出，前端重连照样能从事件表补发。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于提交角色回复与回合终态。"""
        self._session = session

    async def run(
        self,
        claimed: ClaimedReplyJob,
        content: str,
        pose_name: str | None,
        expression_name: str | None,
        now: datetime,
        turn_tokens: int = 0,
        *,
        response_ja: str | None = None,
    ) -> AdoptedReply | None:
        """采用一条回复。

        Args:
            claimed: 领取时拿到的数据，含两个代次。
            content: 回复正文。
            pose_name: 模型选的姿势名；没有可用选项时为 None。
            expression_name: 模型选的表情名；没有可用选项时为 None。
            now: 采用时间。
            turn_tokens: 这一轮写进对话的 token 数，窗口用量按它累加。
            response_ja: 可选的日语配音台词。

        Returns:
            被采用的结果；任务已经被接管、输入已经变化或者回合已经结束时返回 None。
        """
        job = await self._session.scalar(
            select(ReplyJobRow).where(ReplyJobRow.job_id == claimed.job_id)
        )
        if job is None:
            return None
        # 任务行的外键指向这个回合，取不到说明数据被外部改坏。
        turn = (
            await self._session.execute(select(TurnRow).where(TurnRow.turn_id == claimed.turn_id))
        ).scalar_one()

        if job.state == Phase.DONE:
            # 重复采用：返回上次写进去的那条，不重复写。
            # 完成状态和 accepted_message_id 是同一笔事务写的，这里读不到说明
            # 数据被外部改坏：静默返回 None 时这条回复会消失，所以直接抛。
            if turn.accepted_message_id is None:
                raise RuntimeError(f"任务 {job.job_id} 已完成，但回合上没有采用的回复。")
            return AdoptedReply(
                message_id=turn.accepted_message_id,
                turn_id=claimed.turn_id,
                window_id=turn.window_id,
                event_id=None,
            )

        # 两道版本：任务被别人重领过（retry_count 前进），或者用户又发了消息
        # （回合的 input_version 前进），这份草稿都作废。
        if not job.is_running_attempt(claimed.retry_count):
            return None
        if turn.turn_state != "current":
            return None
        if turn.input_version != claimed.expected_input_version:
            return None

        next_seq = await self._session.scalar(
            select(func.coalesce(func.max(MessageRow.message_seq), 0) + 1).where(
                MessageRow.turn_id == turn.turn_id
            )
        )
        message = MessageRow.record_character_reply(
            turn.turn_id,
            next_seq,
            content,
            now,
            pose_name,
            expression_name,
            response_ja=response_ja,
        )
        self._session.add(message)
        await self._session.flush()

        turn.complete(message.message_id, now, turn_tokens)
        # 采用是任务的最后一段：按 adopt 的完成转移落定，不依赖任务是从哪一段直接调用的。
        stage, phase = next_reply_state(ReplyStage.ADOPT, job.state, JobEvent.DONE)
        job.stage = stage.value
        job.state = phase.value
        job.lease_until = None
        job.finished_at = now
        job.updated_at = now
        event = ConversationEventRow.record(
            conversation_id=claimed.conversation_id,
            turn_id=turn.turn_id,
            message_id=message.message_id,
            payload=self._payload(message, turn),
            now=now,
        )
        self._session.add(event)
        await self._session.flush()

        return AdoptedReply(
            message_id=message.message_id,
            turn_id=turn.turn_id,
            window_id=turn.window_id,
            event_id=event.event_id,
        )

    @staticmethod
    def _payload(message: MessageRow, turn: TurnRow) -> dict[str, Any]:
        """组装事件内容：前端拿它就能渲染，不用再查一次。

        Args:
            message: 被采用的回复。
            turn: 所属回合。

        Returns:
            事件载荷。
        """
        return {
            "message_id": message.message_id,
            "turn_id": turn.turn_id,
            "role": message.role,
            "content": message.content,
            "pose_name": message.pose_name,
            "expression_name": message.expression_name,
            "input_version": turn.input_version,
        }
