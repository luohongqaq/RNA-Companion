"""在完整轮边界把当前窗口换成后继窗口，并记下继承到哪一轮。

对话仓储传入事务会话，脚本在切换窗口时记录交接结果和对应事件。
订阅者通过事件服务读取已提交的变更。
"""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.conversation import ConversationEventKind
from ..window.sealed_events import SealedEvents
from ..orm_models import ConversationEventRow, WindowRow, TurnRow


class WindowSwitching:
    """封存当前窗口并开后继窗口。

    判断只看行状态：窗口仍是 current、没有进行中的轮、没有已经建好的后继。
    摘要覆盖到第几轮由调用方带进来，这里不认摘要存在哪张表。

    Args:
        session: 调用方打开的事务会话。
        window_tokens: 窗口额度；给定时核对尾部放得下，放不下就继续等。
    """

    def __init__(self, session: AsyncSession, *, window_tokens: int | None = None) -> None:
        """绑定切窗事务和继承原文的令牌预算。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
            window_tokens: 窗口的令牌上限，用于检查继承原文是否超出预算。
        """
        self._session = session
        self._window_tokens = window_tokens

    async def run(
        self, window_id: str, *, summary_through_turn_seq: int | None, now: datetime,
    ) -> dict | None:
        """把窗口切到后继。

        Args:
            window_id: 要封存的窗口。
            summary_through_turn_seq: 摘要覆盖到第几轮；没有摘要时为 None，整窗原文都带走。
            now: 切换时间。

        Returns:
            后继窗口、继承起点和尾部 token 数；条件不满足或没有可继承的内容时返回 None。
        """

        existing = await self._session.scalar(
            select(WindowRow).where(WindowRow.predecessor_window_id == window_id)
        )
        if existing is not None:
            # 重复触发：同一窗口只开一个后继。
            return self._view(existing, tail_tokens=None)

        old = await self._session.get(WindowRow, window_id)
        if old is None or old.status != "current":
            return None
        open_turn = await self._session.scalar(
            select(TurnRow.turn_id)
            .where(TurnRow.window_id == window_id, TurnRow.turn_state == "current")
            .limit(1)
        )
        if open_turn is not None:
            # 进行中的轮还没收尾，完不成"完整轮边界"。
            return None

        last_turn_seq = int(
            await self._session.scalar(
                select(func.coalesce(func.max(TurnRow.turn_seq), 0)).where(
                    TurnRow.window_id == window_id,
                    TurnRow.turn_state == "complete",
                )
            )
            or 0
        )
        covered = summary_through_turn_seq or 0
        if covered > last_turn_seq:
            return None
        from_turn_seq = covered + 1
        has_tail = from_turn_seq <= last_turn_seq
        if summary_through_turn_seq is None and not has_tail:
            # 没有摘要也没有原文，交不出任何东西。
            return None

        tail_tokens = 0
        if has_tail:
            tail_tokens = int(
                await self._session.scalar(
                    select(func.coalesce(func.sum(TurnRow.turn_token_count), 0)).where(
                        TurnRow.window_id == window_id,
                        TurnRow.turn_seq.between(from_turn_seq, last_turn_seq),
                        TurnRow.turn_state == "complete",
                    )
                )
                or 0
            )
            if self._window_tokens is not None and tail_tokens >= self._window_tokens:
                return None

        old.status, old.sealed_at = "sealed", now
        await SealedEvents(self._session).record(old, now)
        await self._session.flush()

        next_seq = int(
            await self._session.scalar(
                select(func.coalesce(func.max(WindowRow.window_seq), 0)).where(
                    WindowRow.conversation_id == old.conversation_id,
                )
            )
            or 0
        ) + 1
        successor = WindowRow.start(old.conversation_id, next_seq, now)
        successor.predecessor_window_id = window_id
        successor.inherited_from_turn_seq = from_turn_seq if has_tail else None
        self._session.add(successor)
        await self._session.flush()

        self._session.add(
            ConversationEventRow.record(
                old.conversation_id,
                None,
                None,
                {
                    "predecessor_window_id": window_id,
                    "window_id": successor.window_id,
                    "inherited_from_turn_seq": successor.inherited_from_turn_seq,
                    "has_summary": summary_through_turn_seq is not None,
                },
                now,
                kind=ConversationEventKind.HANDOFF_READY,
            )
        )
        await self._session.flush()
        return self._view(successor, tail_tokens=tail_tokens)

    @staticmethod
    def _view(successor: WindowRow, *, tail_tokens: int | None) -> dict:
        """返回切换结果。

        Args:
            successor: 已经建好的后继窗口。
            tail_tokens: 尾部 token 数；重复触发时不知道当时的数，给 None。

        Returns:
            后继窗口标识、继承起点和尾部 token 数。
        """
        return {
            "window_id": successor.window_id,
            "predecessor_window_id": successor.predecessor_window_id,
            "inherited_from_turn_seq": successor.inherited_from_turn_seq,
            "tail_tokens": tail_tokens,
        }
