"""收一条消息的事务脚本：建或推进回合，写消息、任务和回执。

这一层属于持久化：它拿着事务会话，按行状态推进，不调用其他服务、不发外部请求。
应用层是 message_service.py，那里没有任何数据库依赖。
"""

from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import IdempotencyConflictError, InvalidStateError, NotFoundError
from shared.ids import IdGenerator
from shared.jobs import LIVE_JOB_STATES, Phase
from shared.time import BackendTime
from shared.tokens import TokenCounter

from contracts.conversation import AcceptedMessage, MessageCommand, SealState
from ...domain.conversation import ConversationSealed
from ...domain.message import ACCEPT_MESSAGE_OPERATION, TurnInputTooLarge
from ...domain.seal import SealInProgress
from ..mappers import AcceptedMessageMapper
from ..orm_models import (
    ConversationRow, MessageRow, ReplyJobRow, RequestReceiptRow, SealRequestRow, WindowRow, TurnRow,
)


# 这两个状态的任务还可能被执行，追加输入时要作废掉。



class MessageAcceptance:
    """在一个写事务内完成一次收消息。

    它是事务脚本而不是应用服务：判断依据是行状态，所以直接读会话里的行；
    换成仓储接口只会把同一个事务包成一层 UnitOfWork，没有减少耦合。

    Args:
        session: 调用方打开的事务会话。
        counter: 统计本轮用户输入 token 数的计数器；不传时不检查单轮上限。
        turn_input_limit: 一轮累计的用户输入上限；None 表示不检查。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        counter: TokenCounter | None = None,
        turn_input_limit: int | None = None,
    ) -> None:
        """复用仓储传入的数据库会话，用于一并写入消息、回合和回复任务。"""
        self._session = session
        self._counter = counter
        self._turn_input_limit = turn_input_limit

    async def run(self, conversation_id: str, command: MessageCommand, payload_hash: str) -> AcceptedMessage:
        """写入一条用户消息，并返回可直接回放的回执。

        Args:
            conversation_id: 对话标识。
            command: 收消息请求。
            payload_hash: 请求内容指纹，用于区分重放和冲突。

        Returns:
            收消息结果；重放时返回上次的结果。

        Raises:
            NotFoundError: 对话不存在。
            InvalidStateError: 请求带的角色与对话不符。
            IdempotencyConflictError: 同一请求标识提交了不同内容。
            TurnInputTooLarge: 本轮累计的用户输入超过单轮上限。
            ConversationSealed: 这条对话已经归档。
            SealInProgress: 这个窗口正在封存。
        """
        conversation = await self._session.get(ConversationRow, conversation_id)
        if conversation is None:
            raise NotFoundError("对话不存在。")
        if command.character_id is not None and command.character_id != conversation.character_id:
            raise InvalidStateError("角色与对话不符。")

        # 先查回执：命中就原样回放，一行都不写。
        receipt = await self._session.get(RequestReceiptRow, (command.request_id, ACCEPT_MESSAGE_OPERATION))
        if receipt is not None:
            if receipt.payload_hash != payload_hash:
                raise IdempotencyConflictError("同一请求标识提交了不同内容。")
            return AcceptedMessage.from_snapshot(receipt.result_json)

        if conversation.sealed_at is not None:
            raise ConversationSealed("这条对话已经归档，不能再说话。")

        now = BackendTime.now()
        window = await self._current_window(conversation_id, now)
        await self._refuse_when_sealing(window.window_id)
        turn = await self._current_turn(window.window_id)

        # 拒绝发生在写入之前：超长时这个事务里一行都不会留下。
        await self._refuse_oversized_input(turn, command.content)

        if turn is None:
            turn_seq = await self._next_turn_seq(window.window_id)
            turn = TurnRow.start(window.window_id, turn_seq, now)
            self._session.add(turn)
            await self._session.flush()
        else:
            # 追加输入：版本往前一格，之前发出的任务随即作废。
            turn.advance_input(now)
            await self._obsolete_live_jobs(turn.turn_id, now)

        message_seq = await self._next_message_seq(turn.turn_id)
        message = MessageRow.record_user_input(
            turn.turn_id, message_seq, command.content, command.request_id, command.client_created_at, now,
        )
        job = ReplyJobRow.schedule(turn.turn_id, turn.input_version, now)
        self._session.add_all([message, job])
        await self._session.flush()

        accepted = AcceptedMessageMapper.assemble(command.request_id, message, turn, job)
        self._session.add(RequestReceiptRow.record(accepted, payload_hash, now))
        await self._session.flush()
        return accepted

    async def _refuse_when_sealing(self, window_id: str) -> None:
        """这个窗口正在等摘要时拒绝新消息。

        Args:
            window_id: 当前窗口。

        Raises:
            SealInProgress: 这个窗口有一次封存在等。
        """
        pending = await self._session.scalar(
            select(SealRequestRow.request_id).where(
                SealRequestRow.window_id == window_id,
                SealRequestRow.state == SealState.PENDING.value,
            )
        )
        if pending is not None:
            raise SealInProgress("这个窗口正在封存，等它完成或者先取消。")

    async def _refuse_oversized_input(self, turn: TurnRow | None, content: str) -> None:
        """按本轮累计的用户输入拒绝超长的一条。

        Args:
            turn: 进行中的回合；没有时这一条会开新回合。
            content: 待追加的正文。

        Raises:
            TurnInputTooLarge: 本轮累计加上这一条超过单轮上限。
        """
        if self._counter is None or self._turn_input_limit is None:
            return
        saved = await self._turn_input_tokens(turn)
        added = self._counter.count(content)
        if saved + added > self._turn_input_limit:
            raise TurnInputTooLarge(
                f"这条消息约 {added} token，本轮已发 {saved} token，"
                f"超过单轮上限 {self._turn_input_limit} token；请分几条发送。"
            )

    async def _turn_input_tokens(self, turn: TurnRow | None) -> int:
        """累计本回合已经保存的用户输入 token 数。

        Args:
            turn: 进行中的回合；没有时为 None。

        Returns:
            用户消息的 token 总数。
        """
        if turn is None or self._counter is None:
            return 0
        contents = (
            await self._session.scalars(
                select(MessageRow.content).where(
                    MessageRow.turn_id == turn.turn_id,
                    MessageRow.role == "user",
                )
            )
        ).all()
        return sum(self._counter.count(text) for text in contents)

    async def _current_window(self, conversation_id: str, now: datetime) -> WindowRow:
        """返回当前可写窗口，没有就开第一个。

        Args:
            conversation_id: 对话标识。
            now: 当前时间。

        Returns:
            进行中的窗口。
        """
        window = await self._session.scalar(
            select(WindowRow).where(
                WindowRow.conversation_id == conversation_id,
                WindowRow.status == "current",
            )
        )
        if window is not None:
            return window

        last_seq = await self._session.scalar(
            select(func.max(WindowRow.window_seq)).where(WindowRow.conversation_id == conversation_id)
        )
        window = WindowRow.start(conversation_id, (last_seq or 0) + 1, now)
        self._session.add(window)
        await self._session.flush()
        return window

    async def _current_turn(self, window_id: str) -> TurnRow | None:
        """返回窗口里进行中的回合；没有返回 None。

        Args:
            window_id: 窗口标识。

        Returns:
            进行中的回合，或 None。
        """
        return await self._session.scalar(
            select(TurnRow).where(
                TurnRow.window_id == window_id,
                TurnRow.turn_state == "current",
            )
        )

    async def _next_turn_seq(self, window_id: str) -> int:
        """返回该窗口下一个回合序号。

        Args:
            window_id: 窗口标识。

        Returns:
            下一个序号。
        """
        last = await self._session.scalar(
            select(func.max(TurnRow.turn_seq)).where(TurnRow.window_id == window_id)
        )
        return (last or 0) + 1

    async def _next_message_seq(self, turn_id: str) -> int:
        """返回该回合下一个消息序号。

        Args:
            turn_id: 回合标识。

        Returns:
            下一个序号。
        """
        last = await self._session.scalar(
            select(func.max(MessageRow.message_seq)).where(MessageRow.turn_id == turn_id)
        )
        return (last or 0) + 1

    async def _obsolete_live_jobs(self, turn_id: str, now: datetime) -> None:
        """把该回合还可能执行的任务置为作废。

        Args:
            turn_id: 回合标识。
            now: 当前时间。
        """
        await self._session.execute(
            update(ReplyJobRow)
            .where(ReplyJobRow.turn_id == turn_id, ReplyJobRow.state.in_(LIVE_JOB_STATES))
            # 和其它终态一致：清租约、写结束时间，否则任务行看起来还在跑。
            .values(state=Phase.OBSOLETE, lease_until=None, finished_at=now, updated_at=now)
        )
