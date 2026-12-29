"""重新开放当前输入版本的失败或已取消回复。

失败时保留阶段及原文，取消后清除旧原文以重新生成。仓储提交后由消息服务通知派发。
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, Phase

from ...domain.reply_job import next_reply_state
from .read_reply_status import ReplyStatusReading


class ReplyRetry:
    """重开失败或取消的任务，并给它一套新的重试预算。

    只动"当前回合"里对应当前输入版本的那条；重复调用是幂等的——第一次成功，
    之后没有可重试的任务可找。

    Args:
        session: 已开启的事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于恢复用户手动重试的任务。"""
        self._session = session

    async def run(self, conversation_id: str, now: datetime, job_id: str | None = None) -> str | None:
        """把仍与页面所见任务匹配的回复放回待领。

        Args:
            conversation_id: 对话标识。
            now: 重试时间。
            job_id: 页面看到的任务标识，旧调用方可省略。

        Returns:
            被放回的任务标识；没有可重试的任务时返回 None。

        Raises:
            NotFoundError: 对话不存在。
        """
        job = await ReplyStatusReading(self._session).current_job(conversation_id)
        if job is None or job.state not in (Phase.FAILED, Phase.CANCELLED):
            return None
        if job_id is not None and job.job_id != job_id:
            return None

        if job.state == Phase.CANCELLED:
            job.raw_output = None
        # 阶段不回到开头，采用阶段取消后由状态机退到生成阶段。
        stage, phase = next_reply_state(job.stage, job.state, JobEvent.REOPENED)
        job.stage = stage.value
        job.state = phase.value
        job.available_at = now
        job.lease_until = None
        job.finished_at = None
        # retry_count 是领取代次。回退会让旧执行器重新获得续租和写入权限。
        job.failure_count = 0
        job.updated_at = now
        return job.job_id
