"""定义单回合在线召回各分支与总结阶段共用的不可变执行上下文。

由 `RecallContextInputProcessor` 将跨模块契约（角色资料、对话上下文、前驱摘要）
投影为召回模块内部纯领域模型，供长期记忆分支、用户画像分支与合并总结共用，
避免分支之间反复透传大量散装参数，也保持 `domain/` 不跨模块依赖其他业务契约。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from shared.time import BackendTime


@dataclass(frozen=True, kw_only=True)
class RecallChatMessage:
    """投影自对话上下文的单条消息，仅保留召回阶段所需的角色、正文与时间。

    Attributes:
        role: 消息发送方角色（如 `user` 或 `character`）。
        content: 消息正文文本。
        created_at: 消息落库 UTC 时间；缺失时为 None。
    """

    role: str
    content: str
    created_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class RecallExecutionContext:
    """一次在线召回过程中各分支与总结阶段共用的只读执行上下文。

    Attributes:
        recall_id: 本次召回运行的唯一标识。
        execution_epoch: 本次执行的单调递增所有权代次。
        character_id: 所属角色标识。
        conversation_id: 所属对话标识。
        turn_id: 所属对话回合标识。
        input_version: 对应的回合输入版本号。
        snapshot_version: 本回合锁定的唯一记忆目录快照版本号（0 表示空记忆库）。
        search_deadline_at: 搜索探索阶段的 UTC 截止时间。
        character_background: 角色背景提示词字典（来自 `character_profile.to_background_context()`）。
        user_appellation: 角色对用户的称呼（为空时兜底为“对方”）。
        history: 当前窗口已完成的历史消息元组（从旧到新）。
        current_input_messages: 本轮用户最新输入消息元组（从旧到新）。
        predecessor_summary: 可选的前驱窗口摘要正文；无前驱摘要时为 None。
    """

    recall_id: str
    execution_epoch: int
    character_id: str
    conversation_id: str
    turn_id: str
    input_version: int
    snapshot_version: int
    search_deadline_at: datetime
    character_background: dict[str, Any]
    user_appellation: str = "对方"
    history: tuple[RecallChatMessage, ...] = ()
    current_input_messages: tuple[RecallChatMessage, ...] = ()
    predecessor_summary: str | None = None

    def __post_init__(self) -> None:
        """校验关键标识非空并规范化快照版本与用户称呼。"""
        if not self.recall_id.strip() or not self.character_id.strip():
            raise ValueError("召回执行上下文的 recall_id 与 character_id 不能为空。")
        if self.snapshot_version < 0:
            raise ValueError("召回执行上下文的 snapshot_version 不能为负数。")
        normalized_name = self.user_appellation.strip() or "对方"
        if normalized_name != self.user_appellation:
            object.__setattr__(self, "user_appellation", normalized_name)

    def remaining_search_seconds(self, now: datetime | None = None) -> float:
        """计算距离搜索截止时间还剩多少秒，已过期时返回 0.0。

        Args:
            now: 当前时间；省略时取后端当前时间。

        Returns:
            剩余搜索秒数，下限为 0.0。
        """
        current = BackendTime.utc(now or BackendTime.now())
        deadline = BackendTime.utc(self.search_deadline_at)
        return max(0.0, (deadline - current).total_seconds())

    def format_chat_context(self) -> list[dict[str, Any]]:
        """将前驱窗口摘要与本窗已完成历史消息格式化为 `CHAT_CONTEXT` 列表。

        Returns:
            供各分支选材模型与总结模型直接消费的对话上下文条目列表。
        """
        entries: list[dict[str, Any]] = []
        if self.predecessor_summary and self.predecessor_summary.strip():
            entries.append({
                "role": "summary",
                "content": self.predecessor_summary.strip(),
            })
        for message in self.history:
            item: dict[str, Any] = {
                "role": message.role,
                "content": message.content,
            }
            if message.created_at is not None:
                item["time"] = BackendTime.local(message.created_at).strftime("%Y-%m-%d %H:%M")
            entries.append(item)
        return entries

    def format_current_input(self) -> str:
        """将本轮用户发出的多条消息按换行拼接为 `CURRENT_INPUT` 正文。"""
        return "\n".join(
            message.content.strip()
            for message in self.current_input_messages
            if message.content.strip()
        )

    def render_user_name(self, template: str) -> str:
        """将提示词模板中的 `{{ user_name }}` 替换为角色对用户的称呼。"""
        return template.replace("{{ user_name }}", self.user_appellation)


__all__ = [
    "RecallChatMessage",
    "RecallExecutionContext",
]
