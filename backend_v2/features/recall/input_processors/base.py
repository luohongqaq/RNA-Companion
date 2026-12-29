"""提供在线记忆召回预检索、选材与总结阶段共用的上下文格式化规则。

统一 `CHAT_CONTEXT`（前驱摘要 + 整窗历史消息）、`CURRENT_INPUT` 拼接与
提示词模板 `{{ user_name }}` 称呼替换，避免多个服务分别维护相同格式逻辑。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from contracts.conversation import ContextMessage
from shared.time import BackendTime

from ..domain.context import RecallChatMessage

ChatMessageLike = ContextMessage | RecallChatMessage


class RecallContextFormatter:
    """统一格式化召回各阶段使用的对话上下文与提示词称呼。"""

    @staticmethod
    def format_chat_context(
        history: Sequence[ChatMessageLike],
        *,
        predecessor_summary: str | None,
    ) -> list[dict[str, Any]]:
        """将当前窗口完整历史与可选前驱摘要格式化为 `CHAT_CONTEXT` 列表。

        Args:
            history: 当前窗口已完成的历史消息序列。
            predecessor_summary: 可选的前驱窗口摘要正文，非空时置于首位。

        Returns:
            供模型提示词使用的对话上下文条目列表。
        """
        entries: list[dict[str, Any]] = []
        if predecessor_summary and predecessor_summary.strip():
            entries.append({
                "role": "summary",
                "content": predecessor_summary.strip(),
            })
        for message in history:
            item: dict[str, Any] = {
                "role": message.role,
                "content": message.content,
            }
            if message.created_at is not None:
                item["time"] = BackendTime.local(message.created_at).strftime("%Y-%m-%d %H:%M")
            entries.append(item)
        return entries

    @staticmethod
    def format_current_input(messages: Sequence[ChatMessageLike]) -> str:
        """将本轮用户发出的多条消息拼接为 `CURRENT_INPUT` 文本。

        Args:
            messages: 本轮用户消息序列。

        Returns:
            换行拼接后的本轮输入正文。
        """
        return "\n".join(message.content.strip() for message in messages if message.content.strip())

    @staticmethod
    def render_user_name(template: str, user_appellation: str) -> str:
        """将提示词模板中的 `{{ user_name }}` 替换为角色对用户的称呼。

        Args:
            template: 含 `{{ user_name }}` 占位符的提示词原文。
            user_appellation: 角色对用户的称呼。

        Returns:
            替换完成的提示词正文。
        """
        name = user_appellation.strip() or "对方"
        return template.replace("{{ user_name }}", name)
