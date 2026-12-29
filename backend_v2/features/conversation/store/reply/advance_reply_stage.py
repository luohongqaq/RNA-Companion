"""按状态转移表推进回复任务阶段。

执行器完成当前步骤后，脚本按状态转移表计算下一阶段，并核对运行状态与领取代次。
更新未命中时返回空值，原执行器不能再据此继续推进。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobEvent, Phase

from ...domain.reply_job import ReplyStage, next_reply_state
from ..orm_models import ReplyJobRow


class ReplyJobAdvancement:
    """写下一阶段，让任务继续留在执行中。

    不回到待领：同一轮扫描里没必要重新排队，下一段接着跑。阶段只在当前代次
    还持有这条任务时推进，被接管或作废时什么都不写。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于推进回复阶段。"""
        self._session = session

    async def run(
        self, job_id: str, retry_count: int, stage: str, now: datetime,
        *, raw_output: str | None = None,
    ) -> str | None:
        """推进到下一阶段。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的领取代次。
            stage: 刚做完的阶段。
            now: 推进时间。
            raw_output: 生成阶段提交的模型原文。

        Returns:
            下一阶段的取值；任务已经不由这次执行持有时返回 None。
        """
        # 下一段由转移表决定，执行器不需要自己知道顺序。
        next_stage, next_phase = next_reply_state(stage, Phase.RUNNING, JobEvent.DONE)
        if (stage == ReplyStage.GENERATE) != (raw_output is not None):
            raise ValueError("仅生成阶段必须提交模型原文")
        change = (
            update(ReplyJobRow)
            .where(
                ReplyJobRow.job_id == job_id,
                ReplyJobRow.state == Phase.RUNNING,
                ReplyJobRow.retry_count == retry_count,
                ReplyJobRow.stage == ReplyStage(stage),
            )
            .values(
                stage=next_stage.value,
                state=next_phase.value,
                updated_at=now,
            )
        )
        # 同一条条件更新保护阶段和原文，旧代次两者都不能改。
        if raw_output is not None:
            change = change.values(raw_output=raw_output)
        result = await self._session.execute(change)
        return next_stage.value if result.rowcount == 1 else None
