"""验证按键通知的实现：叫醒等待者，超时返回 False。"""

import asyncio

from infrastructure.signals import AsyncioKeyedNotifier


async def test_publish_wakes_the_waiter():
    signal = AsyncioKeyedNotifier()
    woke = asyncio.Event()

    async def wait_once() -> None:
        if await signal.wait("c1", 5.0):
            woke.set()

    async with asyncio.TaskGroup() as group:
        group.create_task(wait_once())
        await asyncio.sleep(0.02)
        signal.publish("c1")

    assert woke.is_set()


async def test_wait_times_out_without_a_signal():
    signal = AsyncioKeyedNotifier()

    assert await signal.wait("c1", 0.02) is False
    # 超时之后不能留下等待者，否则字典会越攒越大。
    assert signal._waiters == {}
