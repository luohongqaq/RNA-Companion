"""将应用边界的异常转换为 HTTP 响应。"""

import logging

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.utils import is_body_allowed_for_status_code
from starlette.exceptions import HTTPException

from shared.errors import (
    BusinessError,
    IdempotencyConflictError,
    InvalidInputError,
    InvalidStateError,
    NotFoundError,
    ServiceUnavailable,
    TemporaryFailure,
)

from .schemas.error import ErrorResponse, ValidationIssue


logger = logging.getLogger("rna_companion.error")


# 业务异常到 HTTP 状态码：业务层只说"错在哪"，回什么码是协议层的决定。
STATUS_BY_ERROR: dict[type[BusinessError], int] = {
    BusinessError: 409,
    NotFoundError: 404,
    InvalidInputError: 422,
    InvalidStateError: 409,
    IdempotencyConflictError: 409,
    ServiceUnavailable: 503,
    TemporaryFailure: 503,
}


def status_for(error: BusinessError) -> int:
    """按异常类型查 HTTP 状态码。

    Args:
        error: 抛出的业务异常。

    Returns:
        HTTP 状态码；没登记的具体类型按 BusinessError 的默认值。
    """
    for kind in type(error).__mro__:
        if kind in STATUS_BY_ERROR:
            return STATUS_BY_ERROR[kind]
    return STATUS_BY_ERROR[BusinessError]


def register_exception_handler(app: FastAPI) -> None:
    """为应用注册业务、协议、输入校验和未知异常的处理器。
    """

    @app.exception_handler(BusinessError)
    async def handle_business_error(_request: Request, exc: BusinessError) -> JSONResponse:
        """按异常类型查状态码，返回错误码和公开消息。
        """
        error = ErrorResponse(code=exc.code, detail=str(exc))
        return JSONResponse(error.model_dump(exclude_unset=True), status_code=status_for(exc))

    @app.exception_handler(HTTPException)
    async def handle_http_error(_request: Request, exc: HTTPException) -> Response:
        """保留 HTTP 状态、结构化详情和异常携带的响应头。
        """
        if not is_body_allowed_for_status_code(exc.status_code):
            return Response(status_code=exc.status_code, headers=exc.headers)

        error = ErrorResponse(code="http_error", detail=jsonable_encoder(exc.detail))
        return JSONResponse(
            error.model_dump(exclude_unset=True),
            status_code=exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        """返回 422 和校验位置及类型。
        """
        error = ErrorResponse(
            code="request_validation_error",
            detail="请求参数校验失败。",
            errors=[
                ValidationIssue(loc=issue["loc"], type=issue["type"])
                for issue in exc.errors()
            ],
        )
        return JSONResponse(error.model_dump(exclude_unset=True), status_code=422)

    @app.exception_handler(Exception)
    async def handle_internal_error(request: Request, exc: Exception) -> JSONResponse:
        """返回公开的 500 响应，并把成因记进应用日志。

        堆栈由服务器写到 stderr；这里补的是日志库里能查的那一份：异常类型、异常
        消息和所属请求。少了这一条，日志库里 500 和 404 长得一样。

        Args:
            request: 当前请求，用来取请求 ID。
            exc: 未被处理的异常。

        Returns:
            不含内部细节的 500 响应。
        """
        request_id = getattr(request.state, "request_id", None)
        logger.error(
            "http_internal_error error_type=%s detail=%s http_request_id=%s",
            type(exc).__name__,
            exc,
            request_id,
            extra={"error_type": type(exc).__name__, "http_request_id": request_id},
        )
        error = ErrorResponse(code="internal_error", detail="服务器内部异常。")
        return JSONResponse(error.model_dump(exclude_unset=True), status_code=500)
