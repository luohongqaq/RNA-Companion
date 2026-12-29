"""按单角色倒序跳查用户实际发言的后端当地日期。

由 `SQLiteConversationStore.list_user_active_days()` 调用，供记忆模块按单角色用户
活跃日推进独立事件卡的遗忘时钟。只统计 `role == 'user'` 的消息，助手回复与
后台任务不推进活跃日。
"""

from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from ..orm_models import ConversationRow, MessageRow, TurnRow, WindowRow


class UserActiveDayListing:
    """在只读会话内倒序跳查单个角色最近若干个用户活跃日。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定由仓储管理的异步只读会话。

        Args:
            session: 当前只读会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        until: date,
        limit: int,
    ) -> tuple[date, ...]:
        """查询截至 `until`（含当天）该角色最近最多 `limit` 个用户发言当地日期。

        采用倒序跳查：每次查到最新一条用户消息后，直接把时间上界跳到该当地日期的
        零点之前，跳过同一天的其余消息，避免全表扫描。

        Args:
            character_id: 目标角色标识。
            until: 查询截止的后端当地日期（含当天）。
            limit: 最多返回的活跃日数。

        Returns:
            按日期升序排列、已去重的当地日期元组。
        """
        if limit <= 0:
            return ()

        # 从 until 次日的当地零点（转为 UTC）开始向前跳查，包含 until 当天的全部消息。
        boundary_utc = BackendTime.utc(BackendTime.local(until + timedelta(days=1)))

        active_days: list[date] = []
        message = MessageRow
        turn = TurnRow
        window = WindowRow
        conversation = ConversationRow

        for _ in range(limit):
            latest_created_at = await self._session.scalar(
                select(message.created_at)
                .join(turn, message.turn_id == turn.turn_id)
                .join(window, turn.window_id == window.window_id)
                .join(conversation, window.conversation_id == conversation.conversation_id)
                .where(
                    conversation.character_id == character_id,
                    message.role == "user",
                    message.created_at < boundary_utc,
                )
                .order_by(message.created_at.desc())
                .limit(1)
            )
            if latest_created_at is None:
                break
            local_day = BackendTime.local(latest_created_at).date()
            active_days.append(local_day)
            # 跳过同一天的其余消息，下次直接从该日当地零点之前继续往前找。
            boundary_utc = BackendTime.utc(BackendTime.local(local_day))

        return tuple(reversed(active_days))
