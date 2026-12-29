"""规范化用户提交的窗口标题。

对话服务在更新窗口前调用标题规则，空白标题恢复默认显示。
窗口归属与实际保存由对话仓储负责，窗口及用量契约见 contracts.conversation。
"""

from dataclasses import dataclass

from shared.errors import InvalidInputError


@dataclass(frozen=True)
class WindowTitle:
    """用户给窗口起的名字。

    名字只是显示用的标签：不参与排序、不要求唯一、随时可以改。

    Attributes:
        value: 规范后的名字；None 表示没起名字。
    """

    MAX_LENGTH = 64

    value: str | None

    @classmethod
    def parse(cls, raw: str | None) -> "WindowTitle":
        """把用户提交的名字规范化。

        去首尾空白；空字符串按"没起名字"处理。

        Args:
            raw: 用户提交的名字。

        Returns:
            规范后的名字对象。

        Raises:
            InvalidInputError: 名字超过长度上限。
        """
        if raw is None:
            return cls(None)
        title = raw.strip()
        if not title:
            return cls(None)
        if len(title) > cls.MAX_LENGTH:
            raise InvalidInputError(f"名字最多 {cls.MAX_LENGTH} 个字。")
        return cls(title)
