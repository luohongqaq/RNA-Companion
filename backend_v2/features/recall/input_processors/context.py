"""准备在线召回各分支与总结阶段共用的不可变执行上下文。

由 `RecallService` 在固定记忆快照版本之后调用。本组件负责读取跨模块公开只读数据
（角色资料、本回合对话上下文及可选前驱窗口摘要），并将其投影为纯领域对象
`RecallExecutionContext`，避免顶层编排服务和各分支服务反复加载或透传散装参数。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from contracts.character import CharacterProfile
from contracts.conversation import ContextMessage, ConversationContext

from ..domain.context import RecallChatMessage, RecallExecutionContext
from ..domain.progress import TurnRecallProgress

GetTurnContext = Callable[[str, str], Awaitable[ConversationContext]]
ReadCharacterProfile = Callable[[str], Awaitable[CharacterProfile]]
ReadPredecessorSummary = Callable[[str], Awaitable[str | None]]


class RecallContextInputProcessor:
    """加载角色资料、对话上下文与前驱摘要并组装 `RecallExecutionContext`。"""

    def __init__(
        self,
        *,
        get_turn_context: GetTurnContext,
        read_profile: ReadCharacterProfile,
        read_predecessor_summary: ReadPredecessorSummary | None = None,
    ) -> None:
        """注入跨模块公开只读回调。

        Args:
            get_turn_context: 按对话与回合读取已完成历史、本轮输入及前驱窗口标识的回调。
            read_profile: 按角色标识读取角色公开资料的回调。
            read_predecessor_summary: 可选按前驱窗口标识读取压缩摘要正文的回调。
        """
        self._get_turn_context = get_turn_context
        self._read_profile = read_profile
        self._read_predecessor_summary = read_predecessor_summary

    async def prepare_context(
        self,
        progress: TurnRecallProgress,
        *,
        snapshot_version: int,
    ) -> RecallExecutionContext:
        """读取并投影本次召回各分支共用的只读执行上下文。

        Args:
            progress: 已认领或恢复的主任务进度快照。
            snapshot_version: 本回合已固定的记忆目录快照版本号。

        Returns:
            包含角色背景、用户称呼、窗口历史、本轮输入与前驱摘要的 `RecallExecutionContext`。
        """
        conversation_context = await self._get_turn_context(
            progress.conversation_id,
            progress.turn_id,
        )
        character_profile = await self._read_profile(progress.character_id)

        predecessor_summary: str | None = None
        if (
            conversation_context.predecessor_window_id is not None
            and self._read_predecessor_summary is not None
        ):
            predecessor_summary = await self._read_predecessor_summary(
                conversation_context.predecessor_window_id,
            )

        return self.build_context(
            recall_id=progress.recall_id,
            execution_epoch=progress.execution_epoch,
            character_id=progress.character_id,
            conversation_id=progress.conversation_id,
            turn_id=progress.turn_id,
            input_version=progress.input_version,
            snapshot_version=snapshot_version,
            search_deadline_at=progress.search_deadline_at,
            character_profile=character_profile,
            conversation_context=conversation_context,
            predecessor_summary=predecessor_summary,
        )

    @classmethod
    def build_context(
        cls,
        *,
        recall_id: str,
        execution_epoch: int,
        character_id: str,
        conversation_id: str,
        turn_id: str,
        input_version: int,
        snapshot_version: int,
        search_deadline_at,
        character_profile: CharacterProfile,
        conversation_context: ConversationContext,
        predecessor_summary: str | None = None,
    ) -> RecallExecutionContext:
        """将角色资料与对话上下文投影为纯领域 `RecallExecutionContext`。"""
        return RecallExecutionContext(
            recall_id=recall_id,
            execution_epoch=execution_epoch,
            character_id=character_id,
            conversation_id=conversation_id,
            turn_id=turn_id,
            input_version=input_version,
            snapshot_version=snapshot_version,
            search_deadline_at=search_deadline_at,
            character_background=character_profile.to_background_context(),
            user_appellation=character_profile.user_appellation,
            history=tuple(cls._project_message(msg) for msg in conversation_context.history),
            current_input_messages=tuple(
                cls._project_message(msg) for msg in conversation_context.current_input
            ),
            predecessor_summary=predecessor_summary,
        )

    @staticmethod
    def _project_message(message: ContextMessage) -> RecallChatMessage:
        """将对话契约消息投影为召回内部纯领域消息。"""
        return RecallChatMessage(
            role=message.role,
            content=message.content,
            created_at=message.created_at,
        )


__all__ = [
    "GetTurnContext",
    "ReadCharacterProfile",
    "ReadPredecessorSummary",
    "RecallContextInputProcessor",
]
