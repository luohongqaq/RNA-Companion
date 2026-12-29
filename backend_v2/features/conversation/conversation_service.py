"""管理对话和窗口，并提供角色排序所需的最近聊天时间。

对话与窗口路由通过这里查询列表、打开对话或修改窗口标题。
窗口分页遵循领域层的条数限制，实际查询由 ConversationStore 完成。
"""

from collections.abc import Sequence
from datetime import datetime

from contracts.conversation import ConversationSummary, OpenConversationResult, WindowPage, Window
from shared.errors import NotFoundError
from .conversation_store import ConversationStore
from .domain.pagination import PAGE_LIMIT_DEFAULT, PAGE_LIMIT_MAX, clamp_page_limit
from .domain.window import WindowTitle


class ConversationService:
    """管理对话与窗口，提供角色排序所需的最近聊天时间。"""

    DEFAULT_PAGE_SIZE = PAGE_LIMIT_DEFAULT
    MAX_PAGE_SIZE = PAGE_LIMIT_MAX
    MAX_WINDOW_TITLE_LENGTH = WindowTitle.MAX_LENGTH

    def __init__(self, conversation_store: ConversationStore) -> None:
        """接入对话仓储。"""
        self._conversation_store = conversation_store

    async def open_conversation(self, character_id: str) -> OpenConversationResult:
        """取得或创建该角色的对话。

        Args:
            character_id: 角色标识。

        Returns:
            对话的公开字段，以及这次是否新建。
        """
        return await self._conversation_store.get_or_create_conversation(character_id)

    async def list_conversations(self, character_id: str) -> tuple[ConversationSummary, ...]:
        """列出一个角色的全部对话，从新到旧。

        Args:
            character_id: 角色标识。

        Returns:
            对话列表项的公开字段；还没有对话时为空元组。
        """
        return await self._conversation_store.list_conversations(character_id)

    async def read_conversation_summary(self, conversation_id: str) -> ConversationSummary:
        """读一条对话的概览：在不在用、当前窗口在哪、最近一次说话在什么时候。

        Args:
            conversation_id: 对话标识。

        Returns:
            对话列表项的公开字段。

        Raises:
            NotFoundError: 对话不存在。
        """
        return await self._conversation_store.read_conversation_summary(conversation_id)

    async def get_last_chat_times(self, character_ids: Sequence[str]) -> dict[str, datetime]:
        """查每个角色最近一次说话的时间。

        角色列表按"最近聊天"排序用它；没聊过天的角色不会出现在结果里。

        Args:
            character_ids: 要查的角色。

        Returns:
            角色标识到最近一条消息时间的映射。
        """

        return await self._conversation_store.get_last_chat_times(character_ids)

    async def list_windows(self, conversation_id: str, cursor: int | None, limit: int) -> WindowPage:
        """按序号从新到旧取一页窗口。

        Args:
            conversation_id: 对话标识。
            cursor: 上一页最后一条的序号；从头开始时不传。
            limit: 本页最多几条。

        Returns:
            本页窗口和下一页游标。
        """
        return await self._conversation_store.list_windows(
            conversation_id, cursor, clamp_page_limit(limit),
        )

    async def require_sealed_window(self, conversation_id: str, window_id: str) -> None:
        """校验封存窗口归属，避免跨对话读取或重试。

        Raises:
            NotFoundError: 该对话下不存在指定的封存窗口。
        """
        if not await self._conversation_store.is_sealed_window(conversation_id, window_id):
            raise NotFoundError("找不到该对话的封存窗口")

    async def rename_window(
        self, conversation_id: str, window_id: str, title: str | None,
    ) -> Window:
        """给一个窗口起名字。

        Args:
            conversation_id: 对话标识。
            window_id: 窗口标识。
            title: 名字；None 或空字符串表示恢复按时间区间显示。

        Returns:
            改完之后的窗口。
        """
        return await self._conversation_store.rename_window(
            conversation_id, window_id, WindowTitle.parse(title).value,
        )
