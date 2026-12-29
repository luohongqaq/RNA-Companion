"""摘要覆盖整窗之后，把窗口换到后继并结束封存请求。

仓储在事务中调用此脚本，校验封存目标后完成窗口交接。
当前对话继续使用，归档整个对话由 complete_conversation_seal 处理。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.conversation import SealState, SealTarget
from ..window.switch_window import WindowSwitching
from ..orm_models import SealRequestRow


class WindowSealCompletion:
    """在摘要已经覆盖整窗之后执行封存。

    顺序是先换窗、再把请求标成完成：换窗失败时请求仍是 pending，前端仍然看到
    "正在封存"，可以取消。二次触发是幂等的——请求已经不是 pending 就直接返回。

    Args:
        session: 调用方打开的事务会话。
        window_tokens: 窗口额度；给定时核对尾部放得下。
    """

    def __init__(self, session: AsyncSession, *, window_tokens: int | None = None) -> None:
        """复用仓储传入的数据库会话，用于提交窗口封存结果。"""
        self._session = session
        self._window_tokens = window_tokens

    async def run(
        self, request_id: str, summary_through_turn_seq: int, now: datetime,
    ) -> dict | None:
        """封存这个请求指向的窗口。

        Args:
            request_id: 封存请求标识。
            summary_through_turn_seq: 摘要覆盖到的最后一轮。
            now: 封存时间。

        Returns:
            新窗口和继承起点；请求不在等、目标不是窗口，或者换不了窗时返回 None。
        """

        request = await self._session.scalar(
            select(SealRequestRow).where(
                SealRequestRow.request_id == request_id,
                SealRequestRow.state == SealState.PENDING.value,
            )
        )
        if request is None or request.target != SealTarget.WINDOW.value:
            return None
        if summary_through_turn_seq < request.through_turn_seq:
            return None

        switched = await WindowSwitching(
            self._session, window_tokens=self._window_tokens,
        ).run(
            request.window_id,
            summary_through_turn_seq=summary_through_turn_seq,
            now=now,
        )
        if switched is None:
            return None

        request.state = SealState.DONE.value
        request.result_window_id = switched["window_id"]
        request.finished_at = now
        await self._session.flush()
        return switched