"""按角色与时间下界查询已完成召回中使用过的独立事件卡标识集合。

由 `SQLiteRecallStore.list_recently_used_event_card_ids()` 调用，供记忆留存服务
在冷却到期事件卡前排除最近 24 个活跃日内仍被召回命中的独立事件卡，无需在每次
回复采用时额外写入事件卡表。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from ..branches.memory.domain.progress import MemoryBranchProgress
from ..branches.memory.domain.tools import SelectionKind
from ..domain.progress import RecallBranch, RecallRunStatus
from .orm_models import RecallBranchProgressRow, TurnRecallProgressRow


class RecentlyUsedEventCardsListing:
    """查询指定角色在给定时间点以来已完成召回中选中的独立事件卡标识集合。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定由仓储管理的只读异步会话。

        Args:
            session: 当前只读会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        *,
        since: datetime,
    ) -> frozenset[str]:
        """扫描角色自 `since`（含）以来已完成的召回进度，收集选中的独立事件卡标识。

        Args:
            character_id: 所属角色标识。
            since: 统计窗口起始时间（UTC，含该时刻）。

        Returns:
            窗口内被在线召回选中的独立事件卡正式文档标识不可变集合。
        """
        since_utc = BackendTime.utc(since)
        parent = TurnRecallProgressRow
        branch = RecallBranchProgressRow
        branch_rows = (await self._session.scalars(
            select(branch)
            .join(parent, parent.recall_id == branch.recall_id)
            .where(
                parent.character_id == character_id,
                parent.run_status == RecallRunStatus.COMPLETED.value,
                parent.completed_at.is_not(None),
                parent.completed_at >= since_utc,
                branch.branch == RecallBranch.MEMORY.value,
            )
        )).all()

        used_card_ids: set[str] = set()
        for branch_row in branch_rows:
            memory_progress = MemoryBranchProgress.from_branch_progress(branch_row.to_domain())
            if memory_progress.final_selection is None or not memory_progress.final_selection.selected:
                continue
            for selected_item in memory_progress.final_selection.selected:
                if selected_item.kind is not SelectionKind.EVENT:
                    continue
                numbered = memory_progress.numbering.resolve(selected_item.id)
                if numbered is not None and numbered.kind is SelectionKind.EVENT:
                    used_card_ids.add(numbered.document_id)
        return frozenset(used_card_ids)
