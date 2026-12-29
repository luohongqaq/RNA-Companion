"""按对话回合与输入版本只读回取已完成召回的最终结果。

由 `SQLiteRecallStore.read_result()` 调用，供 Conversation 在 `prepare` 阶段取回
本回合的召回总结，无需 Conversation 自身持久化或保管 `recall_id`。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.recall import RecallResult

from ..domain.progress import RecallRunStatus
from .orm_models import TurnRecallProgressRow


class RecallResultReading:
    """只读读取指定对话回合和输入版本的已完成 `RecallResult`。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次只读查询使用的异步会话。

        Args:
            session: 由仓储管理的只读异步会话。
        """
        self._session = session

    async def run(
        self,
        conversation_id: str,
        turn_id: str,
        input_version: int,
    ) -> RecallResult | None:
        """按回合与输入版本查询已完成的召回结果。

        Args:
            conversation_id: 所属对话标识。
            turn_id: 目标回合标识。
            input_version: 目标输入版本号。

        Returns:
            对应召回已完成时返回 `RecallResult`；未找到或尚未完成时返回 None。
        """
        row = TurnRecallProgressRow
        progress_row = (await self._session.execute(
            select(row).where(
                row.conversation_id == conversation_id,
                row.turn_id == turn_id,
                row.input_version == input_version,
                row.run_status == RecallRunStatus.COMPLETED.value,
            )
        )).scalar_one_or_none()
        if progress_row is None:
            return None
        return progress_row.to_domain().to_result()
