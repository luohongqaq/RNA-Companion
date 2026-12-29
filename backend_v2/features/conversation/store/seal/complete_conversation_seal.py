"""摘要覆盖整窗之后，归档整条对话并开一条新对话。

仓储在同一事务中完成旧对话封存和新对话创建。
只切换窗口的请求由 complete_window_seal 处理。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.conversation import ConversationEventKind, SealState, SealTarget
from ..window.sealed_events import SealedEvents
from ..orm_models import ConversationEventRow, ConversationRow, SealRequestRow, WindowRow


class ConversationSealCompletion:
    """把整条对话收尾：旧对话归档，新对话从这份摘要开始。

    新对话的第一个窗口指回旧窗口，但不继承原文（`inherited_from_turn_seq` 为空）：
    回复能读前驱摘要，读不到旧原文。归档旧对话、关掉旧窗口、建新对话、开首窗口、标完成
    在同一笔事务里，任何一步失败都整体回滚。

    Args:
        session: 调用方打开的事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入封存整段对话的写事务。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def run(
        self, request_id: str, summary_through_turn_seq: int, now: datetime,
    ) -> dict | None:
        """封存这条对话并开新的。

        Args:
            request_id: 封存请求标识。
            summary_through_turn_seq: 摘要覆盖到的最后一轮。
            now: 封存时间。

        Returns:
            新对话、新窗口和继承关系；请求不在等、目标不是整条对话，或者条件不满足时
            返回 None。
        """

        request = await self._session.scalar(
            select(SealRequestRow).where(
                SealRequestRow.request_id == request_id,
                SealRequestRow.state == SealState.PENDING.value,
            )
        )
        if request is None or request.target != SealTarget.CONVERSATION.value:
            return None
        if summary_through_turn_seq < request.through_turn_seq:
            return None

        old = await self._session.get(ConversationRow, request.conversation_id)
        window = await self._session.get(WindowRow, request.window_id)
        if old is None or old.sealed_at is not None:
            return None
        if window is None or window.status != "current":
            return None

        old.sealed_at = now
        # 对话归档之后它的最后一个窗口也关掉：归档的对话没有"当前窗口"。
        window.status = "sealed"
        window.sealed_at = now
        await SealedEvents(self._session).record(window, now)
        await self._session.flush()

        successor = ConversationRow.start(old.character_id, now)
        successor.predecessor_conversation_id = old.conversation_id
        self._session.add(successor)
        await self._session.flush()

        first_window = WindowRow.start(successor.conversation_id, 1, now)
        first_window.predecessor_window_id = window.window_id
        self._session.add(first_window)
        await self._session.flush()

        self._session.add(
            ConversationEventRow.record(
                old.conversation_id,
                None,
                None,
                {
                    "target": SealTarget.CONVERSATION.value,
                    "previous_conversation_id": old.conversation_id,
                    "conversation_id": successor.conversation_id,
                    "window_id": first_window.window_id,
                    "has_summary": True,
                },
                now,
                kind=ConversationEventKind.HANDOFF_READY,
            )
        )

        request.state = SealState.DONE.value
        request.result_window_id = first_window.window_id
        request.result_conversation_id = successor.conversation_id
        request.finished_at = now
        await self._session.flush()
        return {
            "conversation_id": successor.conversation_id,
            "window_id": first_window.window_id,
            "predecessor_window_id": window.window_id,
            "predecessor_conversation_id": old.conversation_id,
            "inherited_from_turn_seq": None,
        }
