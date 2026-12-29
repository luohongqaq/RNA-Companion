"""任务族共享的并发额度。

派发协程在领取任务前申请并发槽，执行结束或领取失败时归还。
切换配置时，容器可以暂停新申请，等待本池已借出的槽全部归还。
"""

import asyncio


class JobPool:
    """一个有名字的并发额度。

    Args:
        name: 池子名字，日志和排查时用。
        slots: 同时最多跑几条。

    Raises:
        ValueError: 名字为空，或额度不是正整数。
    """

    def __init__(self, name: str, slots: int) -> None:
        """校验池名与并发上限，并建立独立的执行额度。"""
        if not name.strip():
            raise ValueError("池子名字不能为空。")
        if type(slots) is not int or slots <= 0:
            raise ValueError("池子额度必须是正整数。")
        self._name = name
        self._capacity = slots
        self._slots = asyncio.Semaphore(slots)
        self._occupied_slots = 0
        self._all_slots_released = asyncio.Event()
        self._all_slots_released.set()
        self._dispatch_allowed = asyncio.Event()
        self._dispatch_allowed.set()

    def pause(self) -> None:
        """配置切换时暂停新领取，保留已领取任务和续租。"""
        self._dispatch_allowed.clear()

    def resume(self) -> None:
        """通知在 acquire 中等待派发许可的协程继续申请并发槽。"""
        self._dispatch_allowed.set()

    async def wait_idle(self) -> None:
        """等待已借出的槽全部归还。"""
        await self._all_slots_released.wait()

    @property
    def name(self) -> str:
        """返回池子名字。

        Returns:
            创建时给的名字。
        """
        return self._name

    @property
    def slots(self) -> int:
        """返回池子额度。

        Returns:
            同时最多跑几条。
        """
        return self._capacity

    async def acquire(self) -> None:
        """占一个额度，没有空位时等。"""
        while True:
            await self._dispatch_allowed.wait()
            await self._slots.acquire()
            # 等待空槽期间可能暂停派发，此时归还刚取得的槽并重新等许可。
            if self._dispatch_allowed.is_set():
                self._occupied_slots += 1
                self._all_slots_released.clear()
                return
            self._slots.release()

    def release(self) -> None:
        """归还并发槽，最后一个槽归还时通知等待 wait_idle 的协程。"""
        self._occupied_slots -= 1
        if self._occupied_slots == 0:
            self._all_slots_released.set()
        self._slots.release()
