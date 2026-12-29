"""按历史对话回合标识批量读取最近若干回合指定分支的召回过程摘要。

由 `SQLiteRecallStore.read_recent_turn_histories()` 调用。
Conversation 只需按顺序提供最近已采用回合的 `turn_id` 列表，无需保管 `recall_id`；
本脚本据此查询 `turn_recall_progress`、`recall_branch_progress` 与 `recall_steps`，
组装跨对话回合滑动窗口历史。
"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.execution import RecallStep
from ..domain.progress import RecallBranch, RecallRunStatus, RecallTurnHistory
from ..domain.selection import RecallReason
from .orm_models import RecallBranchProgressRow, RecallStepRow, TurnRecallProgressRow


class RecentTurnHistoriesReading:
    """按调用方给定的历史 `turn_id` 顺序读取对应回合指定分支的召回步骤与终选载荷。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次只读查询使用的异步会话。

        Args:
            session: 由仓储管理的只读异步会话。
        """
        self._session = session

    async def run(
        self,
        conversation_id: str,
        turn_ids: Sequence[str],
        *,
        branch: RecallBranch = RecallBranch.MEMORY,
    ) -> tuple[RecallTurnHistory, ...]:
        """批量读取指定对话回合中最新已完成的指定分支召回轨迹。

        同一回合若因用户追加消息存在多个输入版本，只取 `input_version` 最大的已完成记录。
        返回顺序严格保持与传入 `turn_ids` 一致，没有已完成召回的回合自动跳过。

        Args:
            conversation_id: 所属对话标识。
            turn_ids: 按时间顺序排列的最近已采用对话回合标识序列。
            branch: 需要读取轨迹的召回分支，默认长期记忆分支。

        Returns:
            对应历史回合的 `RecallTurnHistory` 元组。
        """
        ordered_turn_ids = list(dict.fromkeys(turn_id for turn_id in turn_ids if turn_id.strip()))
        if not ordered_turn_ids:
            return ()

        row = TurnRecallProgressRow
        progress_rows = (await self._session.execute(
            select(row)
            .where(
                row.conversation_id == conversation_id,
                row.turn_id.in_(ordered_turn_ids),
                row.run_status == RecallRunStatus.COMPLETED.value,
            )
            .order_by(row.input_version.desc())
        )).scalars().all()

        # 每个 turn_id 只保留最新已完成输入版本的召回记录。
        latest_by_turn: dict[str, TurnRecallProgressRow] = {}
        for progress_row in progress_rows:
            if progress_row.turn_id not in latest_by_turn:
                latest_by_turn[progress_row.turn_id] = progress_row

        if not latest_by_turn:
            return ()

        recall_ids = [progress_row.recall_id for progress_row in latest_by_turn.values()]
        branch_rows = (await self._session.execute(
            select(RecallBranchProgressRow).where(
                RecallBranchProgressRow.recall_id.in_(recall_ids),
                RecallBranchProgressRow.branch == branch.value,
            )
        )).scalars().all()
        branch_by_recall_id = {branch_row.recall_id: branch_row for branch_row in branch_rows}

        step_rows = (await self._session.execute(
            select(RecallStepRow)
            .where(
                RecallStepRow.recall_id.in_(recall_ids),
                RecallStepRow.branch == branch.value,
            )
            .order_by(RecallStepRow.recall_id.asc(), RecallStepRow.step_index.asc())
        )).scalars().all()

        steps_by_recall_id: dict[str, list[RecallStep]] = {}
        for step_row in step_rows:
            steps_by_recall_id.setdefault(step_row.recall_id, []).append(step_row.to_domain())

        histories: list[RecallTurnHistory] = []
        for turn_id in ordered_turn_ids:
            progress_row = latest_by_turn.get(turn_id)
            if progress_row is None:
                continue
            branch_row = branch_by_recall_id.get(progress_row.recall_id)
            raw_selection = (
                (branch_row.progress_json or {}).get("final_selection")
                if branch_row is not None
                else None
            )
            selection_payload = dict(raw_selection) if isinstance(raw_selection, dict) else None
            histories.append(RecallTurnHistory(
                turn_id=progress_row.turn_id,
                input_version=progress_row.input_version,
                branch=branch,
                reason=RecallReason(progress_row.reason) if progress_row.reason else None,
                steps=tuple(steps_by_recall_id.get(progress_row.recall_id, ())),
                selection_payload=selection_payload,
                completed_at=progress_row.completed_at,
            ))
        return tuple(histories)
