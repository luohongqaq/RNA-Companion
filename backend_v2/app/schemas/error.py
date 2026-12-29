"""定义 HTTP 错误响应。"""

from pydantic import BaseModel, JsonValue


class ValidationIssue(BaseModel):
    """指出一个请求字段的校验错误。

    Attributes:
        loc: 出错字段的位置路径列表。
        type: Pydantic 校验错误类型标识。
    """

    loc: list[str | int]
    type: str


class ErrorResponse(BaseModel):
    """统一普通 HTTP 错误的 JSON 字段。

    Attributes:
        code: 稳定的错误码字符串。
        detail: 面向调用方的错误详情。
        errors: 请求校验失败时的字段级错误列表；其他错误为 None。
    """

    code: str
    detail: JsonValue
    errors: list[ValidationIssue] | None = None
