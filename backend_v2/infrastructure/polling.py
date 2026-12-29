"""用一个可合并的唤醒信号和超时轮询驱动后台处理。

每个实例独立调度一个协程。调用方提供单轮处理方法，业务记录由调用方查询。
退出上下文时唤醒空闲协程，已开始的处理完成后再退出。
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Self


logger = logging.getLogger("rna_companion.polling")


class PollingWorker:
    """在异步上下文内串行执行同一个处理方法。"""

    def __init__(
        self, handler: Callable[[], Awaitable[object]], *, polling_interval: float, name: str,
        run_immediately: bool = True,
    ) -> None:
        """设置单轮处理方法与唤醒方式。

        Args:
            handler: 每次唤醒时执行的异步方法，返回值由业务调用方使用，轮询器忽略。
            polling_interval: 空闲时最多等待的秒数。
            name: 后台任务名，用于诊断失败。
            run_immediately: 启动时是否立即处理一次积压。
        """
        if polling_interval <= 0:
            raise ValueError("轮询间隔必须大于零")
        self._handler = handler
        self._polling_interval = polling_interval
        self._name = name
        self._run_immediately = run_immediately
        self._polling_stopped = True
        self._poll_requested = asyncio.Event()
        self._polling_task: asyncio.Task[None] | None = None

    def wake(self) -> None:
        """合并重复通知，让空闲协程立即运行或在当前处理结束后再跑一轮。"""
        self._poll_requested.set()

    async def __aenter__(self) -> Self:
        """进入上下文时启动轮询。"""
        await self.start()
        return self

    async def start(self) -> None:
        """启动唯一的后台协程。"""
        if self._polling_task is not None:
            raise RuntimeError(f"{self._name} 已启动")
        self._polling_stopped = False
        if self._run_immediately:
            self.wake()
        self._polling_task = asyncio.create_task(self._run_polling_loop(), name=self._name)

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出上下文时等待轮询结束。"""
        await self.stop()

    async def stop(self) -> None:
        """停止接收下一轮工作，等待当前处理完成。"""
        self._polling_stopped = True
        self.wake()
        try:
            if self._polling_task is not None:
                await self._polling_task
        finally:
            self._polling_task = None
            self._poll_requested.clear()

    async def _run_polling_loop(self) -> None:
        """等待通知或超时，单轮异常记录后继续轮询。"""
        while not self._polling_stopped:
            try:
                async with asyncio.timeout(self._polling_interval):
                    await self._poll_requested.wait()
            except TimeoutError:
                pass
            if self._polling_stopped:
                return

            # 读取前清掉本轮信号，处理期间到达的通知留给下一轮。
            self._poll_requested.clear()
            try:
                await self._handler()
            except Exception:
                logger.exception("polling.failed worker=%s", self._name)
