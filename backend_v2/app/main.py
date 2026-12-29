"""创建 FastAPI 应用并装配 HTTP 路由、鉴权与跨域中间件。"""

import hmac
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from .container import build_container
from .config import settings
from .exceptions import register_exception_handler
from .request_logging import LogDecorator
from .schemas.error import ErrorResponse
from .routes.characters import router as character_router
from .routes.character_wizard import router as character_wizard_router
from .routes.conversations import router as conversation_router
from .routes.events import router as events_router
from .routes.memories import router as memories_router
from .routes.messages import router as messages_router
from .routes.windows import router as windows_router
from .routes.settings import router as settings_router
from .routes.preferences import router as preferences_router
from .routes.system import router as system_router
from .routes.tts import router as tts_router


logger = logging.getLogger("rna_companion.lifecycle")
# 这些路径在桌面端探测启动或浏览器预检时不要求携带访问令牌。
PUBLIC_PATHS = frozenset({"/health"})


def register_api_token_auth(app: FastAPI, api_token: str | None) -> None:
    """在配置了本机访问令牌时，为业务接口启用 Bearer Token 校验。

    令牌通常由 Electron 主进程启动后端时通过环境变量 `RNA_V2_API_TOKEN` 注入，
    用来防止本机其他网页或脚本直接调用无鉴权接口。未配置令牌时不注册中间件，
    保留命令行独立调试的便利。
    """
    if api_token is None:
        return

    @app.middleware("http")
    async def verify_api_token(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """放行预检与健康检查，其余请求必须携带匹配的 Bearer Token。"""
        if request.method == "OPTIONS" or request.url.path in PUBLIC_PATHS:
            return await call_next(request)

        authorization = request.headers.get("authorization", "")
        scheme, separator, provided_token = authorization.partition(" ")
        is_valid = (
            separator == " "
            and scheme.lower() == "bearer"
            and hmac.compare_digest(provided_token.strip(), api_token)
        )
        if not is_valid:
            error = ErrorResponse(code="unauthorized", detail="缺少或无效的访问令牌。")
            return JSONResponse(
                error.model_dump(exclude_unset=True),
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await call_next(request)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """启动应用容器，退出时反向收尾。
    """
    container = build_container(settings)
    app.state.container = container
    await container.start()
    try:
        yield
    finally:
        await container.stop()
        del app.state.container


def create_app(*, api_token: str | None = None) -> FastAPI:
    """创建 FastAPI 应用并装配 HTTP 路由与可选的访问令牌校验。
    """
    app = FastAPI(title="RNA Companion", version="0.2.0", lifespan=lifespan)

    register_exception_handler(app)
    register_api_token_auth(app, api_token)

    app.include_router(character_router)
    app.include_router(character_wizard_router)
    app.include_router(conversation_router)
    app.include_router(messages_router)
    app.include_router(events_router)
    app.include_router(windows_router)
    app.include_router(memories_router)
    app.include_router(settings_router)
    app.include_router(preferences_router)
    app.include_router(tts_router)
    # 健康检查属于运行时探针，不带版本前缀。
    app.include_router(system_router)
    return app


app = create_app(
    api_token=settings.api_token.get_secret_value() if settings.api_token is not None else None,
)
cors_app = CORSMiddleware(
    app,
    allow_origins=settings.allowed_cors_origins,
    # 不开凭据：接口没有 Cookie 鉴权，只使用显式 Bearer Token。
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Last-Event-ID", "X-Request-ID"],
    expose_headers=[
        "X-Request-ID",
        "X-TTS-Provider",
        "X-TTS-Cache-Hit",
        "X-TTS-Skip-Reason",
    ],
)

@LogDecorator
async def asgi_app(scope: Scope, receive: Receive, send: Send) -> None:
    """接收 Uvicorn 的 ASGI 请求并交给配置了 CORS 的应用。
    """
    await cors_app(scope, receive, send)
