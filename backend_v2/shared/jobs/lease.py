"""租约：多久算掉线、多久续一次，以及"在租约下等一段外部工作"。

三种任务族共用同一套模型：租约只表示"最近一次心跳之后多久没动静"，不表示
"一次任务最多多久"。回复的生成、后台的摘要和记忆都会调模型，时间不可预知，
所以执行器在等模型的时候同时等心跳，续一次租再接着等。
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import TypeVar


T = TypeVar("T")


class Lease:
    """一组租约参数和靠它完成的等待。

    Args:
        seconds: 租约时长，也是进程崩溃后别人接手前的最长等待。
        heartbeat: 两次续租之间等多久；默认取租约的三分之一，漏一两次心跳也不会掉线。

    Raises:
        ValueError: 租约或心跳不是正数。
    """

    def __init__(self, seconds: float, *, heartbeat: float | None = None) -> None:
        """校验租约时长与心跳间隔，保证首次续租早于租约到期。"""
        if seconds <= 0:
            raise ValueError("租约时长必须是正数。")
        interval = seconds / 3 if heartbeat is None else heartbeat
        if interval <= 0:
            raise ValueError("心跳间隔必须是正数。")
        self._seconds = seconds
        self._heartbeat = interval

    @property
    def seconds(self) -> float:
        """返回租约时长。

        Returns:
            从领取或续租算起的秒数。
        """
        return self._seconds

    @property
    def heartbeat(self) -> float:
        """返回两次续租之间的间隔。

        Returns:
            心跳秒数。
        """
        return self._heartbeat

    def deadline(self, now: datetime) -> datetime:
        """算出这次领取或续租的到期时间。

        Args:
            now: 领取或续租的时间。

        Returns:
            到期时间，和 now 同一时区。
        """
        return now + timedelta(seconds=self._seconds)

    async def run_under(
        self,
        operation: Awaitable[T],
        renew: Callable[[], Awaitable[bool]],
        *,
        name: str | None = None,
    ) -> T | None:
        """在租约下等一段可能比租约长的工作，期间按心跳续租。

        工作正常结束就返回结果；续租失败说明任务已经被别人接手，取消这段工作并
        返回 None，调用方不能再落任何结果。

        Args:
            operation: 要等的那件事；被取消时它必须能安全中止。
            renew: 续一次租，返回任务是否还在这次领取名下。
            name: 工作协程的名字，排查时用。

        Returns:
            工作的结果；租约丢失时返回 None。
        """

        running = asyncio.create_task(operation, name=name)
        try:
            while True:
                done, _ = await asyncio.wait({running}, timeout=self._heartbeat)
                if running in done:
                    return running.result()
                if not await renew():
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
                    return None
        finally:
            if not running.done():
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)


# 回复一次生成只调一次模型：租约短一点，进程崩溃后别人很快就能接手。
REPLY_LEASE = Lease(15.0)
# 后台生成（摘要、记忆）一次领取会调模型、还要写库：租约宽一些，执行器按心跳续。
BACKGROUND_LEASE = Lease(60.0)
