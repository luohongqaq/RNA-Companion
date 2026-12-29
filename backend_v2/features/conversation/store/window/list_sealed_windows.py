"""按封存时间和窗口标识分页读取已封存窗口的登记事实。

历史查询与封存事件交付共用事实汇总，按窗口统计完整轮和归属日期。
这里只读窗口、回合和消息的元数据，正文与消息标识留给执行期的窗口原文读取。
分页用严格大于游标的复合键，游标由调用方传回，不在这里记扫描进度。
"""

from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from contracts.conversation import SealedWindowFacts

from ..orm_models import ConversationRow, MessageRow, WindowRow, TurnRow


class SealedWindowListing:
    """读一页已封存窗口，并把轮次与消息投影成登记事实。

    Args:
        session: 已开启的只读数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入查询封存窗口和完整轮统计的会话。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def run(
        self, after: tuple[datetime, str] | None, limit: int,
    ) -> tuple[SealedWindowFacts, ...]:
        """读一页已封存窗口。

        Args:
            after: 上一页末项的 (sealed_at, window_id)；从头开始时为 None。
            limit: 本页最多几条。

        Returns:
            按封存时间和窗口标识升序的窗口事实；没有更多时为空元组。
        """

        windows = await self._read_sealed_windows(after, limit)
        return await self.read_facts(windows)

    async def read_facts(self, windows) -> tuple[SealedWindowFacts, ...]:
        """批量读取选中窗口的轮次与消息元数据，空批次立即返回。

        Args:
            windows: 包含角色、对话归属和封存时间的窗口行。

        Returns:
            按传入窗口顺序汇总的封存事实，空输入返回空元组。
        """
        if not windows:
            return ()
        turns = await self._read_turns(tuple(window.window_id for window in windows))
        messages = await self._read_messages(tuple(turn.turn_id for turn in turns))
        return tuple(self._build_facts(window, turns, messages) for window in windows)

    async def read_one(self, window_id: str) -> SealedWindowFacts | None:
        """按标识复核已登记窗口，沿用登记时的完整轮判定。

        Args:
            window_id: 待查询的窗口标识。

        Returns:
            指定窗口的封存事实，窗口不存在或未封存时返回 None。
        """
        windows = await self._read_sealed_windows(None, 1, window_id=window_id)
        facts = await self.read_facts(windows)
        return facts[0] if facts else None

    async def _read_sealed_windows(
        self, after: tuple[datetime, str] | None, limit: int, *, window_id: str | None = None,
    ):
        """读一页已封存的窗口，带上角色归属。

        Args:
            after: 上一页末项的位置；None 表示从头开始。
            limit: 本页最多几条。
            window_id: 指定时只查询该窗口。

        Returns:
            按封存时间和窗口标识升序的窗口行。
        """

        statement = (
            select(
                WindowRow.window_id,
                WindowRow.conversation_id,
                WindowRow.predecessor_window_id,
                WindowRow.sealed_at,
                ConversationRow.character_id,
            )
            .join(
                ConversationRow,
                ConversationRow.conversation_id == WindowRow.conversation_id,
            )
            .where(WindowRow.status == "sealed", WindowRow.sealed_at.is_not(None))
            .order_by(WindowRow.sealed_at, WindowRow.window_id)
            .limit(limit)
        )
        if window_id is not None:
            statement = statement.where(WindowRow.window_id == window_id)
        if after is not None:
            sealed_at, window_id = after
            # 同一时间戳的窗口靠窗口标识继续往后翻，两页之间不漏也不重。
            statement = statement.where(
                or_(
                    WindowRow.sealed_at > sealed_at,
                    and_(
                        WindowRow.sealed_at == sealed_at,
                        WindowRow.window_id > window_id,
                    ),
                )
            )
        return (await self._session.execute(statement)).all()

    async def _read_turns(self, window_ids: tuple[str, ...]):
        """读这一页窗口里的全部回合，包括未完成和残缺的轮。

        Args:
            window_ids: 本页窗口标识。

        Returns:
            按窗口和轮次序号排列的回合行。
        """

        statement = (
            select(
                TurnRow.window_id,
                TurnRow.turn_id,
                TurnRow.turn_seq,
                TurnRow.turn_state,
                TurnRow.accepted_message_id,
            )
            .where(TurnRow.window_id.in_(window_ids))
            .order_by(TurnRow.window_id, TurnRow.turn_seq)
        )
        return (await self._session.execute(statement)).all()

    async def _read_messages(self, turn_ids: tuple[str, ...]):
        """读这些回合的消息，用于判断回复是否与采用结果一致。

        Args:
            turn_ids: 回合标识。

        Returns:
            按回合和消息序号排列的消息行。
        """

        if not turn_ids:
            return ()
        statement = (
            select(
                MessageRow.turn_id,
                MessageRow.message_id,
                MessageRow.role,
                MessageRow.message_seq,
                MessageRow.created_at,
            )
            .where(MessageRow.turn_id.in_(turn_ids))
            .order_by(MessageRow.turn_id, MessageRow.message_seq)
        )
        return (await self._session.execute(statement)).all()

    @staticmethod
    def _build_facts(window, turns, messages) -> SealedWindowFacts:
        """把一个窗口的回合和消息汇总成登记事实。

        只有同时满足"回合已完成、有用户输入、恰有一条角色回复且与采用结果
        一致"的轮才算完整轮；其余轮计入总数，让登记方据此识别异常窗口。

        Args:
            window: 窗口行。
            turns: 本页全部回合行。
            messages: 本页全部消息行。

        Returns:
            窗口的登记事实。
        """

        by_turn: dict[str, list] = {}
        for message in messages:
            by_turn.setdefault(message.turn_id, []).append(message)

        window_turns = [turn for turn in turns if turn.window_id == window.window_id]
        complete: list[tuple[object, object]] = []
        for turn in window_turns:
            rows = by_turn.get(turn.turn_id, ())
            users = [row for row in rows if row.role == "user"]
            replies = [row for row in rows if row.role == "character"]
            if (
                turn.turn_state != "complete"
                or not users
                or len(replies) != 1
                or replies[0].message_id != turn.accepted_message_id
            ):
                continue
            complete.append((turn, users[0]))

        dates = sorted({BackendTime.local(user.created_at).date() for _, user in complete})
        return SealedWindowFacts(
            window_id=window.window_id,
            conversation_id=window.conversation_id,
            character_id=window.character_id,
            predecessor_window_id=window.predecessor_window_id,
            sealed_at=window.sealed_at,
            through_turn_seq=max((turn.turn_seq for turn, _ in complete), default=0),
            complete_count=len(complete),
            turn_total=len(window_turns),
            attribution_dates=tuple(dates),
        )
