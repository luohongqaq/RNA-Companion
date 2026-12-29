"""按字符串键广播的进程内通知器。"""

import asyncio

from shared.signals import KeyedNotifier


class AsyncioKeyedNotifier(KeyedNotifier):
    """用 asyncio 的 Event 实现按键通知。

    每次等待新建一个 Event：Event 的 set 是粘性的，复用会让下一次等待直接就绪。
    """

    def __init__(self) -> None:
        """初始化按通知键分组的等待者集合。"""
        self._waiters: dict[str, set[asyncio.Event]] = {}

    def publish(self, key: str) -> None:
        """叫醒等这个键的所有等待者。

        Args:
            key: 键，通常是对话标识。
        """
        for waiter in self._waiters.get(key, ()):
            waiter.set()

    async def wait(self, key: str, timeout: float) -> bool:
        """等一次通知，或者等到超时。

        Args:
            key: 键，通常是对话标识。
            timeout: 最长等待秒数；到点就返回，调用方照常去查一次。

        Returns:
            是否真的收到了通知；超时返回 False。
        """
        waiter = asyncio.Event()
        self._waiters.setdefault(key, set()).add(waiter)
        try:
            await asyncio.wait_for(waiter.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            waiters = self._waiters.get(key)
            if waiters is not None:
                waiters.discard(waiter)
                if not waiters:
                    del self._waiters[key]
