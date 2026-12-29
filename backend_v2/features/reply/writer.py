"""声明从已冻结的生成输入产生候选回复的端口。

ReplyService 通过此端口使用真实或占位生成器。生成器接收已经组装好的消息，
返回的草稿仍需对话模块决定是否采用。
"""

from abc import ABC, abstractmethod

from contracts.reply import ReplyDraft
from .domain.reply_input import ReplyInput


class ReplyWriter(ABC):
    """把一次请求变成一条草稿。

    Args:
        input: 组装好的输入：角色材料、历史、当前输入。

    Returns:
        候选回复。
    """

    @abstractmethod
    async def write(self, input: ReplyInput) -> ReplyDraft:
        """产出一条候选回复。

        草稿要带上可复核的原文：采用那一段不再调模型，只从原文重新解析出正文
        和视觉。真实模型给的是返回的 JSON，占位实现按同一格式写一份。

        Args:
            input: 组装好的输入：角色材料、历史、当前输入。

        Returns:
            候选回复。
        """
