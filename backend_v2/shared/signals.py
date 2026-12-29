"""进程内信号的端口形状：按字符串键叫醒等待者。"""

from abc import ABC, abstractmethod


class KeyedNotifier(ABC):
    """把"这个键有事了"告诉正等着的人；等待带超时。

    只说明调用方需要什么；用哪种并发原语实现由装配处决定，实现留在基础设施。

    只在本进程内有效：别的进程发生的事收不到，那些路径靠轮询或心跳兜底。
    所以它只是把延迟从"下一次轮询"降到"一次唤醒"，不是正确性的一部分。
    """

    @abstractmethod
    def publish(self, key: str) -> None:
        """叫醒等这个键的所有等待者。

        Args:
            key: 键，通常是对话标识。
        """

    @abstractmethod
    async def wait(self, key: str, timeout: float) -> bool:
        """等一次通知，或者等到超时。

        Args:
            key: 键，通常是对话标识。
            timeout: 最长等待秒数；到点就返回，调用方照常去查一次。

        Returns:
            是否真的收到了通知；超时返回 False。
        """
