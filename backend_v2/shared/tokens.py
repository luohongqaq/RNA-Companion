"""token 计数的形状：只说明怎么数，谁来实现是基础设施的事。"""

from collections.abc import Sequence
from typing import Protocol


class TokenCounter(Protocol):
    """统计文本的 token 数。

    全项目只有一种计数方式：本地的 DeepSeek 分词器。所以这里只用结构说明调用方需要
    什么样的对象，不写抽象基类、也不要实现去继承——没有第二个实现，继承只会多一层
    要维护的东西。真出现第二种计数方式时，再改成抽象基类。
    """

    @property
    def version(self) -> str:
        """返回分词器版本标识。

        Returns:
            稳定的版本串；冻结输入时和输入一起记下来。
        """

    def count(self, text: str) -> int:
        """统计一段文本的 token 数。

        Args:
            text: 待统计的文本。

        Returns:
            这段文本的 token 数。
        """

    def count_messages(self, messages: Sequence[tuple[str, str]]) -> int:
        """按消息协议统计一次请求的 token 数。

        Args:
            messages: (角色, 正文) 序列；角色用模型协议里的名字。

        Returns:
            含消息协议开销的 token 数。
        """

    def find_prefix_end(self, text: str, max_tokens: int) -> int:
        """返回不超过 `max_tokens` 的原文最长前缀结束字符下标。

        调用方可据此直接切出 `text[:end]`，既不破坏多字节字符，
        也无需在业务层手写二分查找。

        Args:
            text: 待截断的原始文本。
            max_tokens: 允许占用的最大 token 数。

        Returns:
            满足 `count(text[:end]) <= max_tokens` 的最大字符结束下标（0 到 `len(text)`）。
        """
