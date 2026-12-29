"""登记一次手动封存，并校验这个窗口现在能不能封。

仓储传入会话和封存目标，脚本检查已有请求和当前回合后登记封存。
提交由仓储负责，等待摘要与后续交接由交接服务协调。
"""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.errors import NotFoundError

from contracts.conversation import SealRequest, SealState, SealTarget
from ...domain.conversation import ConversationSealed
from ...domain.seal import NothingToSeal, SealInProgress, TurnInProgress
from ..mappers import SealRequestMapper
from ..orm_models import ConversationRow, SealRequestRow, WindowRow, TurnRow


class SealBeginning:
    """校验并把封存请求写进库里。

    请求已经存在时原样返回，不重复登记；对话已归档、窗口里有进行中的回合、
    一次封存还没完，或者还没有完整的一轮，都在写入之前拒绝。

    Args:
        session: 调用方打开的事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于发起窗口封存。"""
        self._session = session

    async def run(
        self, conversation_id: str, request_id: str, target: SealTarget, now: datetime,
    ) -> tuple[SealRequest, bool]:
        """登记封存请求。

        Args:
            conversation_id: 对话标识。
            request_id: 客户端生成的幂等标识。
            target: 封一个窗口，还是封整条对话。
            now: 发起时间。

        Returns:
            封存请求，以及这次是不是新登记的。

        Raises:
            NotFoundError: 对话或封存请求不存在。
            ConversationSealed: 这条对话已经归档。
            NothingToSeal: 窗口里还没有完整的一轮。
            TurnInProgress: 这一轮还在生成。
            SealInProgress: 这个窗口已经有一次封存在等。
        """

        existing = await self._session.get(SealRequestRow, request_id)
        if existing is not None:
            if existing.conversation_id != conversation_id:
                raise NotFoundError("封存请求不存在。")
            return SealRequestMapper.from_row(existing), False

        conversation = await self._session.get(ConversationRow, conversation_id)
        if conversation is None:
            raise NotFoundError("对话不存在。")
        if conversation.sealed_at is not None:
            raise ConversationSealed("这条对话已经归档，不能再封存。")

        window = await self._session.scalar(
            select(WindowRow).where(
                WindowRow.conversation_id == conversation_id,
                WindowRow.status == "current",
            )
        )
        if window is None:
            raise NothingToSeal("这一窗还没有说过话。")

        pending = await self._session.scalar(
            select(SealRequestRow.request_id).where(
                SealRequestRow.window_id == window.window_id,
                SealRequestRow.state == SealState.PENDING.value,
            )
        )
        if pending is not None:
            raise SealInProgress("这个窗口正在封存，等它完成或者先取消。")

        open_turn = await self._session.scalar(
            select(TurnRow.turn_id)
            .where(
                TurnRow.window_id == window.window_id,
                TurnRow.turn_state == "current",
            )
            .limit(1)
        )
        if open_turn is not None:
            raise TurnInProgress("这一轮还在生成，等它说完再封存。")

        through_turn_seq = int(
            await self._session.scalar(
                select(func.coalesce(func.max(TurnRow.turn_seq), 0)).where(
                    TurnRow.window_id == window.window_id,
                    TurnRow.turn_state == "complete",
                )
            )
            or 0
        )
        if through_turn_seq == 0:
            raise NothingToSeal("这一窗还没有完整的一轮。")

        row = SealRequestRow.start(
            request_id, conversation_id, window.window_id, target, through_turn_seq, now,
        )
        self._session.add(row)
        await self._session.flush()
        return SealRequestMapper.from_row(row), True