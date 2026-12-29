"""读取当前输入版本对应的回复任务及其可执行操作。

查询、取消和重试共用同一条关联规则。复用调用方的读会话或写事务，
避免加载模型输入、原文和内部错误详情，旧版本的终态任务不参与判断。
"""

from datetime import datetime

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from contracts.conversation import ReplyStatus, ReplyStatusView
from shared.errors import NotFoundError
from shared.jobs import Phase
from ..orm_models import ConversationRow, ReplyJobRow, TurnRow, WindowRow


class ReplyStatusReading:
    """在同一快照中区分对话不存在、没有当前回合和当前任务。"""

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储打开的会话。"""
        self._session = session

    async def current_job(self, conversation_id: str) -> ReplyJobRow | None:
        """读取当前任务，对话不存在时抛出 NotFoundError。"""
        query = (
            select(ConversationRow.conversation_id, ReplyJobRow)
            .select_from(ConversationRow)
            .outerjoin(WindowRow, and_(
                WindowRow.conversation_id == ConversationRow.conversation_id,
                WindowRow.status == "current",
            ))
            .outerjoin(TurnRow, and_(
                TurnRow.window_id == WindowRow.window_id,
                TurnRow.turn_state == "current",
            ))
            .outerjoin(ReplyJobRow, and_(
                ReplyJobRow.turn_id == TurnRow.turn_id,
                ReplyJobRow.expected_input_version == TurnRow.input_version,
            ))
            .where(ConversationRow.conversation_id == conversation_id)
            .options(load_only(
                ReplyJobRow.job_id, ReplyJobRow.turn_id, ReplyJobRow.expected_input_version,
                ReplyJobRow.state, ReplyJobRow.stage, ReplyJobRow.failure_count, ReplyJobRow.available_at,
            ))
        )
        row = (await self._session.execute(query)).one_or_none()
        if row is None:
            raise NotFoundError("对话不存在。")
        return row.ReplyJobRow

    async def run(self, conversation_id: str, now: datetime) -> ReplyStatusView:
        """把任务运行态转换为当前回复状态，自动退避只持续到可领取时刻。"""
        job = await self.current_job(conversation_id)
        if job is None or job.state in (Phase.DONE, Phase.OBSOLETE):
            return ReplyStatusView(state=ReplyStatus.IDLE)
        state = ReplyStatus(job.state)
        if job.state == Phase.READY and job.failure_count > 0 and job.available_at > now:
            state = ReplyStatus.RETRYING
        return ReplyStatusView(
            state=state, turn_id=job.turn_id, input_version=job.expected_input_version, job_id=job.job_id,
        )
