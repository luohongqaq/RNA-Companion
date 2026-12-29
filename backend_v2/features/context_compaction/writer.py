"""摘要生成的端口：怎么把提示词和输入交给模型。

这一层只说"要一份摘要文本"，不关心是哪个模型供应商；实现和执行池一起由装配处注入。
"""

from abc import ABC, abstractmethod
from typing import Any


class CompactionWriter(ABC):
    """把一份已经排好的输入交给模型，取回它写的 JSON 文本。"""

    @abstractmethod
    async def write(self, system_prompt: str, payload: dict[str, Any]) -> str:
        """生成一次摘要。

        Args:
            system_prompt: 已经替换过称呼的系统提示词。
            payload: 模型协议要求的输入。

        Returns:
            模型返回的正文，应当是一个 JSON 对象。

        Raises:
            JobExecutionError: 模型请求失败或响应无法使用。
        """
