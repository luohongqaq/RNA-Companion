"""为回复、压缩和记忆流程提供对话上下文。

容器将查询方法交给回复、压缩和记忆服务。这里直接返回对话仓储的公开结果，
回复模块根据前驱标识读取摘要，压缩模块负责组装模型协议，记忆模块按封存
顺序扫描窗口。
"""

from datetime import date, datetime

from contracts.conversation import (
    Conversation, ConversationContext, MessageRecord, SealedWindowFacts, WindowSource,
)

from .conversation_store import ConversationStore


class ContextService:
    """读取回合与窗口材料，按调用方的契约组织结果。"""

    def __init__(self, conversation_store: ConversationStore) -> None:
        """接入对话仓储。

        Args:
            conversation_store: 提供对话和窗口查询的仓储。
        """
        self._conversation_store = conversation_store

    async def get_conversation(self, conversation_id: str) -> Conversation:
        """按标识返回一条对话的公开字段。

        Args:
            conversation_id: 对话标识。

        Returns:
            指定对话的公开资料。
        """
        return await self._conversation_store.get_conversation(conversation_id)

    async def get_turn_context(
        self, conversation_id: str, turn_id: str,
    ) -> ConversationContext:
        """取某一回合的上下文。

        历史只包含已经完成的回合；当前回合的消息单独给，候选回复不在其中。
        窗口交接之后，历史从继承起点开始，进过摘要的轮次不再出现。

        Args:
            conversation_id: 对话标识。
            turn_id: 要回复的回合。

        Returns:
            历史、当前输入，以及这个窗口接着哪个窗口；每条消息带角色、正文和落库时间。

        Raises:
            NotFoundError: 对话不存在。
        """

        return await self._conversation_store.get_turn_context(conversation_id, turn_id)

    async def read_message(self, message_id: str) -> MessageRecord | None:
        """按消息标识读取单条消息及其所属对话和角色标识。

        Args:
            message_id: 消息唯一标识。

        Returns:
            单条消息公开视图；不存在时返回 None。
        """
        return await self._conversation_store.read_message(message_id)

    async def list_recent_adopted_turn_ids(
        self,
        conversation_id: str,
        *,
        before_turn_id: str | None = None,
        limit: int = 3,
    ) -> tuple[str, ...]:
        """按对话读取最近若干个已正式采用的回合标识（从旧到新）。

        Args:
            conversation_id: 所属对话标识。
            before_turn_id: 可选排除的当前回合标识。
            limit: 最多返回的回合数，默认 3。

        Returns:
            已正式采用回合的 `turn_id` 元组，供在线记忆召回读取近期历史轨迹。
        """
        return await self._conversation_store.list_recent_adopted_turn_ids(
            conversation_id, before_turn_id=before_turn_id, limit=limit,
        )

    async def read_sealed_window_source(
        self, window_id: str, character_id: str,
    ) -> WindowSource | None:
        """读取属于指定角色的完整封存原文，归属或完整性不符时返回 None。

        封存后轮次固定，先核对事实再按最后一个完整轮的序号读取原文。

        Args:
            window_id: 待查询的窗口标识。
            character_id: 预期拥有该窗口的角色标识。

        Returns:
            已核实的窗口原文和前驱材料。窗口不存在、未封存、角色不符或回合不完整时返回 None。
        """
        return await self._conversation_store.read_sealed_window_source(window_id, character_id)

    async def read_window_source(self, window_id: str, through_turn_seq: int) -> WindowSource:
        """读冻结点以内的原文、对话归属和前驱原文。

        摘要模块读不到对话的表，装配处把这个方法传给它当回调。查询结果沿用对话契约。

        Args:
            window_id: 窗口标识。
            through_turn_seq: 冻结点。

        Returns:
            对话标识、完整回合和前驱窗口的材料。
        """
        return await self._conversation_store.read_window_source(window_id, through_turn_seq)

    async def read_window_conversation_ids(self, window_ids: tuple[str, ...]) -> dict[str, str]:
        """按窗口批量取对话标识。

        摘要任务按对话串行，派发前要先知道每个窗口属于哪条对话。

        Args:
            window_ids: 窗口标识。

        Returns:
            窗口标识到对话标识的映射。
        """
        return await self._conversation_store.read_window_conversation_ids(window_ids)

    async def list_sealed_windows(
        self, after: tuple[datetime, str] | None, limit: int,
    ) -> tuple[SealedWindowFacts, ...]:
        """按封存时间翻页读取已封存窗口的登记事实。

        供历史核对使用：包含已归档对话，不按角色过滤。
        调用方把上一页末项的 (sealed_at, window_id) 传回 after 继续翻页。

        Args:
            after: 上一页末项的位置；从头开始时为 None。
            limit: 本页最多几条。

        Returns:
            按封存时间和窗口标识升序的窗口事实；没有更多时为空元组。
        """
        return await self._conversation_store.list_sealed_windows(after, limit)

    async def list_user_active_days(
        self, character_id: str, until: date, limit: int,
    ) -> tuple[date, ...]:
        """按单角色读取截至指定日期最近的用户发言当地日期。

        供记忆留存服务推进独立事件卡的遗忘时钟，避免记忆模块跨边界读取对话消息表。

        Args:
            character_id: 目标角色标识。
            until: 查询截止的后端当地日期（含当天）。
            limit: 最多返回的活跃日数。

        Returns:
            按日期升序排列、已去重的当地日期元组。
        """
        return await self._conversation_store.list_user_active_days(character_id, until, limit)
