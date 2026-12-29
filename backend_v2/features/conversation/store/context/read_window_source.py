"""读一个窗口的完整回合，组成窗口原文。

仓储在读会话中传入窗口和冻结点，脚本按轮次整理用户消息和采用的回复。
调用方将这些公开回合与前驱材料组合，压缩模块自行构造模型协议。
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from contracts.conversation import SourceMessage, TurnSource

from ..orm_models import MessageRow, TurnRow


class WindowSourceReading:
    """按轮次顺序读一个窗口的完整回合。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话，用于读取窗口原文。"""
        self._session = session

    async def run(
        self, window_id: str, through_turn_seq: int, from_turn_seq: int = 1,
    ) -> tuple[TurnSource, ...]:
        """读一个窗口里连续的一段完整回合。

        Args:
            window_id: 窗口标识。
            through_turn_seq: 读到第几轮。
            from_turn_seq: 起点，默认从第一轮开始。

        Returns:
            完整回合，从旧到新；每个回合带用户消息和被采用的回复。
        """

        rows = (
            await self._session.execute(
                select(
                    TurnRow.turn_id,
                    TurnRow.window_id,
                    TurnRow.turn_seq,
                    TurnRow.input_version,
                    MessageRow.message_id,
                    MessageRow.message_seq,
                    MessageRow.role,
                    MessageRow.content,
                    MessageRow.pose_name,
                    MessageRow.expression_name,
                    MessageRow.created_at,
                )
                .join(MessageRow, MessageRow.turn_id == TurnRow.turn_id)
                .where(
                    TurnRow.window_id == window_id,
                    TurnRow.turn_seq >= from_turn_seq,
                    TurnRow.turn_seq <= through_turn_seq,
                    TurnRow.turn_state == "complete",
                )
                .order_by(TurnRow.turn_seq, MessageRow.message_seq)
            )
        ).all()

        grouped: dict[str, dict[str, Any]] = {}
        for (
            turn_id, owner_window, turn_seq, input_version,
            message_id, message_seq, role, content, pose_name, expression_name, created_at,
        ) in rows:
            turn = grouped.setdefault(
                turn_id,
                {
                    "window_id": owner_window,
                    "turn_seq": turn_seq,
                    "input_version": input_version,
                    "user_messages": [],
                    "accepted_reply": None,
                },
            )
            message = SourceMessage(
                message_id=message_id,
                turn_id=turn_id,
                message_seq=message_seq,
                role=role,
                content=content,
                visual=WindowSourceReading._visual(pose_name, expression_name),
                created_at=created_at,
                local_date=BackendTime.local(created_at).date(),
            )
            if role == "character":
                turn["accepted_reply"] = message
            else:
                turn["user_messages"].append(message)

        turns = []
        for turn_id, turn in grouped.items():
            if turn["accepted_reply"] is None:
                # 完整轮一定有被采用的回复；没有说明数据坏了，交给上层按失败处理。
                continue
            turns.append(
                TurnSource(
                    turn_id=turn_id,
                    window_id=turn["window_id"],
                    turn_seq=turn["turn_seq"],
                    input_version=turn["input_version"],
                    user_messages=tuple(turn["user_messages"]),
                    accepted_reply=turn["accepted_reply"],
                )
            )
        turns.sort(key=lambda item: item.turn_seq)
        return tuple(turns)

    @staticmethod
    def _visual(pose_name: str | None, expression_name: str | None) -> dict[str, str] | None:
        """把角色回复的姿势和表情排成模型协议里的形状。

        Args:
            pose_name: 姿势名。
            expression_name: 表情名。

        Returns:
            两项都有的字典；用户消息或旧数据返回 None。
        """
        if pose_name is None and expression_name is None:
            return None
        return {"pose_name": pose_name, "expression_name": expression_name}
