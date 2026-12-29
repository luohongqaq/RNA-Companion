"""把一次请求内的多层调用串成一条链。"""

import asyncio
import logging
from contextlib import AbstractContextManager
from contextvars import ContextVar, Token
from functools import wraps
from inspect import isasyncgenfunction, iscoroutinefunction, isgeneratorfunction, unwrap
from itertools import count
from time import perf_counter
from typing import Any, Callable


logger = logging.getLogger("rna_companion.stage")

# 默认值用 "-" 而不是空串：后台任务和启动期的调用本来就不属于任何请求，
# 留一个显式占位比让它看起来像字段丢了更好查。
_request_id: ContextVar[str] = ContextVar("request_id", default="-")
_current_span: ContextVar[str] = ContextVar("current_span", default="-")
_span_ids = count(1)


class Trace(AbstractContextManager):
    """固定一段执行内的请求标识和当前节点，退出时还原。

    每层 LogStage 进入时读取当前节点当父节点，退出时还原成进入前的值，
    所以并发任务各自持有自己的上下文，不会串链。
    """

    def __init__(self, request_id: str) -> None:
        """记下这次请求的标识并分配根节点。

        Args:
            request_id: HTTP 入口生成的请求标识，同一次请求的所有记录共用。
        """
        self.request_id = request_id
        self.span_id = str(next(_span_ids))
        self._tokens: list[Token] = []

    def __enter__(self) -> "Trace":
        """把请求标识和根节点设为当前值。

        Returns:
            自身，供调用方读取 span_id 写入口记录。
        """
        self._tokens = [_request_id.set(self.request_id), _current_span.set(self.span_id)]
        return self

    def __exit__(self, *_exc: object) -> None:
        """按进入的逆序还原上下文，异常继续向外抛。
        """
        for token in reversed(self._tokens):
            token.var.reset(token)


class LogStage:
    """把一次同步或异步调用记成一条带父子关系的日志。

    Args:
        operation: 记录里的操作名，例如 settings.get。
    """

    def __init__(self, operation: str) -> None:
        """记录将写入调用链日志的操作名。"""
        self.operation = operation

    def __call__(self, function: Callable) -> Callable:
        """按原函数是否协程分别包装，并保留名称和文档。

        Args:
            function: 要记录的同步函数或协程函数。

        Returns:
            记录耗时和结果后再返回原结果的包装函数。
        """
        # 生成器函数调用时只创建对象、不执行函数体，测到的会是 0 毫秒。
        # 与其给出一条看起来正常但错误的记录，不如在定义时就拒绝。
        if isgeneratorfunction(unwrap(function)) or isasyncgenfunction(unwrap(function)):
            raise TypeError(
                f"{function.__qualname__} 是生成器，@LogStage 测不到迭代过程的耗时；"
                "要记录这段时间，请把装饰器放在消费它的一侧。"
            )

        # 装饰器叠加时外层看到的是同步包装函数，按 __wrapped__ 判断才不会把协程当同步函数调用。
        if iscoroutinefunction(unwrap(function)):

            @wraps(function)
            async def call(*args: Any, **kwargs: Any) -> Any:
                """记录异步调用的一次执行。"""
                started, span, parent, token = self._enter()
                status, error_type = "ok", None
                try:
                    return await function(*args, **kwargs)
                except asyncio.CancelledError:
                    status = "cancelled"
                    raise
                except Exception as exc:
                    # 只观察并记录，随后原样抛出，不改变调用方的错误处理。
                    status, error_type = "error", type(exc).__name__
                    raise
                finally:
                    self._leave(started, span, parent, token, status, error_type)

            return call

        @wraps(function)
        def call(*args: Any, **kwargs: Any) -> Any:
            """记录同步调用的一次执行。"""
            started, span, parent, token = self._enter()
            status, error_type = "ok", None
            try:
                return function(*args, **kwargs)
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except Exception as exc:
                status, error_type = "error", type(exc).__name__
                raise
            finally:
                self._leave(started, span, parent, token, status, error_type)

        return call

    def _enter(self) -> tuple[float, str, str, Token]:
        """进入操作：记下父节点，分配自己的节点并设为当前。

        Returns:
            开始时间、自己的节点、父节点和用于还原的令牌。
        """
        parent = _current_span.get()
        span = str(next(_span_ids))
        token = _current_span.set(span)
        return perf_counter(), span, parent, token

    def _leave(
        self, started: float, span: str, parent: str, token: Token, status: str, error_type: str | None,
    ) -> None:
        """先还原上下文，再写这一次操作的结果。

        Args:
            started: 进入操作时的 perf_counter 读数。
            span: 本次操作的节点标识。
            parent: 进入操作时的当前节点。
            token: 进入操作时拿到的还原令牌。
            status: ok、error 或 cancelled。
            error_type: 失败时的异常类名。
        """
        # 先还原：写日志这一步若出错，上下文也不会停在错误的节点上。
        _current_span.reset(token)
        logger.info(
            self.operation,
            extra={
                # 列名沿用 http_request_id：同一次请求的所有记录靠它串在一起。
                "http_request_id": _request_id.get(),
                "span_id": span,
                "parent_id": parent,
                "operation": self.operation,
                # 用 status 列区分结果，不靠日志级别：业务失败不该打成 ERROR 噪音。
                "status": status,
                "error_type": error_type,
                "duration_ms": (perf_counter() - started) * 1000,
            },
        )
