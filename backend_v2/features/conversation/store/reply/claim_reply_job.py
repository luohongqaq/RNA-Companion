"""领取一条回复任务。

调度器只提供候选标识。脚本在写事务中检查同一串行键是否已被占用，
领取成功后设置租约并递增领取代次。执行器后续凭该代次续租和提交结果。
"""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import Phase
from ...domain.reply_job import ClaimedReplyJob
from ..orm_models import ConversationRow, ReplyJobRow, TurnRow, WindowRow


class ReplyJobClaiming:
    """把一条待领任务改成执行中，并挡住同一对话的第二个执行者。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于领取同一对话的回复任务。"""
        self._session = session

    async def run(
        self, job_id: str, now: datetime, lease_until: datetime,
    ) -> ClaimedReplyJob | None:
        """领取一条任务。

        Args:
            job_id: 任务标识。
            now: 领取时间。
            lease_until: 这次领取的租约到期时间。

        Returns:
            领取成功时返回执行需要的数据；领不到时返回 None。
        """
        # 按主键查，最多命中一行；命中两行说明结构不对，直接抛。
        found = (
            await self._session.execute(
                select(
                    TurnRow.turn_id,
                    ReplyJobRow.expected_input_version,
                    ReplyJobRow.retry_count,
                    ReplyJobRow.stage,
                    WindowRow.conversation_id,
                    ConversationRow.character_id,
                )
                .join(TurnRow, TurnRow.turn_id == ReplyJobRow.turn_id)
                .join(WindowRow, WindowRow.window_id == TurnRow.window_id)
                .join(ConversationRow, ConversationRow.conversation_id == WindowRow.conversation_id)
                .where(ReplyJobRow.job_id == job_id)
            )
        ).one_or_none()
        if found is None:
            return None

        # 串行键检查放在事务里而不是内存里：多进程、多实例下也只有这一处算数。
        # 写事务一进来就持锁，所以"先检查再更新"之间不会被别人插队。
        busy = await self._session.scalar(
            select(ReplyJobRow.job_id)
            .join(TurnRow, TurnRow.turn_id == ReplyJobRow.turn_id)
            .join(WindowRow, WindowRow.window_id == TurnRow.window_id)
            .where(
                WindowRow.conversation_id == found.conversation_id,
                ReplyJobRow.job_id != job_id,
                ReplyJobRow.state == Phase.RUNNING,
                ReplyJobRow.lease_until > now,
            )
            .limit(1)
        )
        if busy is not None:
            return None

        # 状态在 WHERE 里复核：候选从被扫到到被领取之间，可能已经被作废或已被领走。
        # retry_count 是领取代次，只管"这次执行归谁"；失败次数另有 failure_count，
        # 由失败收尾推进。两者分开，租约过期和启动收回就不会消耗重试预算。
        result = await self._session.execute(
            update(ReplyJobRow)
            .where(
                ReplyJobRow.job_id == job_id,
                ReplyJobRow.state == Phase.READY,
                ReplyJobRow.available_at <= now,
            )
            .values(
                state=Phase.RUNNING,
                lease_until=lease_until,
                retry_count=ReplyJobRow.retry_count + 1,
                updated_at=now,
            )
        )
        if result.rowcount == 0:
            return None

        # 代次取这次加一之后的值，不是读到的旧值。
        return ClaimedReplyJob(
            job_id=job_id,
            turn_id=found.turn_id,
            conversation_id=found.conversation_id,
            expected_input_version=found.expected_input_version,
            retry_count=found.retry_count + 1,
            stage=found.stage,
            character_id=found.character_id,
        )
