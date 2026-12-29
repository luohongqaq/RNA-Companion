"""给召回日志附加回合、召回记录和并发分支标识。

召回入口建立上下文，子任务各自补充所在分支。上下文仅在当前调用内有效，
无需把对话或进度对象沿调用链传给模型适配器。
"""

import asyncio
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path


class RecallLogger(logging.LoggerAdapter):
    """为已有日志追加当前异步任务的定位信息。"""

    _scope = ContextVar("recall_log_scope", default=())

    @contextmanager
    def scope(self, **identifiers: object) -> Iterator[None]:
        """在当前调用范围内附加业务标识，退出时恢复外层标识。

        Args:
            identifiers: 仅传内部标识、分支名或阶段名。

        Yields:
            继承外层标识的日志上下文。
        """
        token = self._scope.set(self._scope.get() + tuple(identifiers.items()))
        try:
            yield
        finally:
            self._scope.reset(token)

    def process(self, msg, kwargs):
        """在消息末尾追加标识，保留原有日志事件名和格式参数。"""
        for key, value in self._scope.get():
            if f"{key}=" not in msg:
                msg += f" {key}={value}".replace("%", "%%")
        return msg, kwargs

    @contextmanager
    def operation(self, name: str) -> Iterator[None]:
        """记录中断所在的读写步骤，保留原异常和取消语义。

        Args:
            name: 可从日志定位的业务操作。

        Yields:
            需要定位等待时间的代码段。
        """
        started = time.monotonic()
        try:
            yield
        except asyncio.CancelledError:
            self.info("recall.interrupted operation=%s duration_ms=%.0f", name, (time.monotonic() - started) * 1000)
            raise
        except Exception as exc:
            self.warning(
                "recall.operation_failed operation=%s error_type=%s location=%s duration_ms=%.0f",
                name, type(exc).__name__, self.location(exc), (time.monotonic() - started) * 1000,
            )
            raise

    @staticmethod
    def location(error: BaseException) -> str:
        """只提取异常发生的文件、函数与行号，避免写入异常携带的对话和请求。"""
        trace = error.__traceback__
        if trace is None:
            return "unknown"
        while trace.tb_next is not None:
            trace = trace.tb_next
        code = trace.tb_frame.f_code
        return f"{Path(code.co_filename).name}:{code.co_name}:{trace.tb_lineno}"


logger = RecallLogger(logging.getLogger("rna_companion.recall"), {})
