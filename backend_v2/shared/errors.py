"""定义业务异常及其稳定的错误码。

HTTP 状态码由 app/exceptions.py 决定。后台执行器按异常类型处理任务，
内部诊断字段交给 JobFailure 保存，不拼入面向调用方的消息。
"""


class BusinessError(Exception):
    """表示可向调用方说明的业务失败。"""

    code = "business_error"


class NotFoundError(BusinessError):
    """表示业务对象不存在。"""

    code = "not_found"


class InvalidStateError(BusinessError):
    """表示当前业务状态不允许执行操作。"""

    code = "invalid_state"


class InvalidInputError(BusinessError):
    """表示输入违反业务规则。"""

    code = "invalid_input"


class IdempotencyConflictError(BusinessError):
    """表示同一幂等键对应不同的请求内容。"""

    code = "idempotency_conflict"


class ServiceUnavailable(BusinessError):
    """表示这个部署没有装配完成该操作需要的服务。"""

    code = "service_unavailable"


class JobExecutionError(BusinessError):
    """任务失败的公共信息，具体异常使用暂时或永久失败子类。"""

    def __init__(
        self, message: str, *, error_type: str | None = None,
        status_code: int | None = None, provider_code: str | None = None,
        model: str | None = None,
    ) -> None:
        """分开保存公开消息与内部诊断信息。

        Args:
            message: 可公开的简短说明。
            error_type: 已识别的原始错误类型。
            status_code: 外部服务返回的 HTTP 状态码。
            provider_code: 供应商错误码，不包含原始响应正文。
            model: 此次请求使用的模型名。
        """
        super().__init__(message)
        self.error_type = error_type
        self.status_code = status_code
        self.provider_code = provider_code
        self.model = model


class TemporaryFailure(JobExecutionError):
    """允许重试，是否继续由任务的重试预算和业务条件决定。"""

    code = "temporary_failure"


class PermanentFailure(JobExecutionError):
    """表示重试也不会变好的失败。

    任务层见到它直接收尾：原因在输入或存量数据里，再跑一次只会烧掉一次完整的生成。
    """

    code = "permanent_failure"


class StoredPayloadError(PermanentFailure):
    """表示库里存的冻结内容已经无法按当前格式读取。"""

    code = "stored_payload_error"
