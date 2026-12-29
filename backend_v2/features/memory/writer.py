"""记忆生成的端口：怎么把提示词和输入交给模型。

返回模型正文和用量。生成器负责保存用量、检查正文和解析业务数据。
三条链共用同一个端口，区别只在提示词和素材包。
"""

from abc import ABC, abstractmethod

from shared.llm import LlmMessage, LlmResponse


class MemoryWriter(ABC):
    """把一份已经排好的输入交给模型，取回正文和用量。"""

    @abstractmethod
    async def write(self, messages: tuple[LlmMessage, ...]) -> LlmResponse:
        """调用一次记忆模型并返回响应。

        Args:
            messages: 固定的初始请求及本次采样的多轮纠错历史。

        Returns:
            模型名称、正文和输入输出用量，未提供的计数为空。

        Raises:
            JobExecutionError: 模型服务请求失败。
        """
