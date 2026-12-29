"""记录 HTTP 请求结果和服务端耗时。"""

import logging
from functools import update_wrapper
from time import perf_counter
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from infrastructure.logging import Trace


logger = logging.getLogger("rna_companion.http")


class LogDecorator:
    """装饰 ASGI 入口，记录 HTTP 请求结果和耗时。"""

    def __init__(self, func: ASGIApp) -> None:
        """保存入口函数并保留其元信息。
        """
        self.func = func
        update_wrapper(self, func)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """记录从进入装饰器到 ASGI 应用退出的耗时。

        这次请求的记录是整条链的根节点：后续每个带 @LogStage 的调用都挂在它下面。
        SSE 的耗时包含连接持续时间。响应未开始时状态码为空。
        """
        if scope["type"] != "http":
            await self.func(scope, receive, send)
            return

        started_at = perf_counter()
        request_id = uuid4().hex
        status_code = None

        async def send_with_request_id(message: Message) -> None:
            """在 HTTP 响应开始时记录状态并写入请求 ID。
            """
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        trace = Trace(request_id)
        # 异常处理器要把成因记到同一次请求名下；id 只存在这里和响应头里。
        scope.setdefault("state", {})["request_id"] = request_id
        try:
            with trace:
                await self.func(scope, receive, send_with_request_id)
        finally:
            route = getattr(scope.get("route"), "path", "-")
            fields = {
                "http_request_id": request_id,
                "span_id": trace.span_id,
                "parent_id": None,
                "operation": f"{scope['method']} {route}",
                # 响应没开始就退出，说明客户端断开或异常被外层吞掉，单独标出来。
                "status": "closed" if status_code is None else "ok" if status_code < 400 else "error",
                "method": scope["method"],
                "route": route,
                "status_code": status_code,
                "duration_ms": (perf_counter() - started_at) * 1000,
            }
            # 同一个 fields 字典既用于格式化控制台文本，也通过 extra 传给日志写入器。
            # extra 让请求 ID、状态码和耗时能按独立列写入 SQLite
            logger.info(
                "http_request method=%(method)s route=%(route)s status_code=%(status_code)s "
                "status=%(status)s duration_ms=%(duration_ms).2f span_id=%(span_id)s "
                "http_request_id=%(http_request_id)s",
                fields,
                extra=fields,
            )
