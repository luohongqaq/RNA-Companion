"""将模型请求异常分类为暂时失败或永久失败。

供模型适配器在请求边界调用。只提取状态码、错误码和模型名，避免原始响应
或连接信息进入公开消息。重试与入库由各模块的任务执行器负责。
"""

import re

from openai import APIConnectionError, APIResponseValidationError, APIStatusError, APITimeoutError

from shared.errors import JobExecutionError, PermanentFailure, TemporaryFailure

from .providers import LlmProviderAdapter, select_provider


class LlmFailureClassifier:
    """统一识别模型请求失败，未识别的异常原样抛出。"""

    @classmethod
    def classify(
        cls, error: Exception, model: str, *, adapter: LlmProviderAdapter | None = None,
    ) -> JobExecutionError:
        """按 SDK 异常类型识别失败原因。

        Args:
            error: 模型请求抛出的异常。
            model: 本次请求指定的模型名。
            adapter: 工厂按连接选择的适配器，省略时沿用请求地址判断。

        Returns:
            含公开消息与诊断字段的任务异常。

        Raises:
            Exception: 未识别的请求异常或程序错误，保留原异常。
        """
        match error:
            # SDK 超时异常继承自连接异常，必须优先匹配。
            case APITimeoutError() | TimeoutError():
                message = "模型服务请求超时。"
            case APIConnectionError() | ConnectionError():
                message = "模型服务连接失败。"
            case APIStatusError():
                if adapter is None:
                    adapter = select_provider(None, error.request.url.host)
                return cls._classify_status(error, model, adapter)
            case APIResponseValidationError():
                message = "模型服务响应格式异常。"
            case _:
                raise error

        return TemporaryFailure(
            message, error_type=type(error).__name__, model=model,
            status_code=getattr(error, "status_code", None),
        )

    @classmethod
    def _classify_status(
        cls, error: APIStatusError, model: str, adapter: LlmProviderAdapter,
    ) -> JobExecutionError:
        """先识别供应商明确的诊断，再按 HTTP 状态码分类。

        Args:
            error: SDK 返回的 HTTP 错误。
            model: 请求的模型名。
            adapter: 负责解释供应商错误码的适配器。

        Returns:
            保留原始异常类型和错误码的任务异常。

        Raises:
            APIStatusError: 没有匹配的分类规则。
        """
        code = cls._provider_code(error)
        failure, message = adapter.classify_failure(code) or cls._http_failure(error)

        return failure(
            message, error_type=type(error).__name__, status_code=error.status_code,
            provider_code=code, model=model,
        )

    @staticmethod
    def _provider_code(error: APIStatusError) -> str | None:
        """提取文本或整数错误码，丢弃结构化正文和非标识符内容。

        Args:
            error: SDK 状态异常，错误码可能位于嵌套的 error 对象中。

        Returns:
            规范化的供应商错误码，缺失或格式异常时返回 None。
        """
        code = error.code
        if code is None and isinstance(error.body, dict):
            nested = error.body.get("error")
            if isinstance(nested, dict):
                code = nested.get("code")
        if type(code) is int:
            code = str(code)
        if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", code):
            return code
        return None

    @staticmethod
    def _http_failure(error: APIStatusError) -> tuple[type[JobExecutionError], str]:
        """根据 HTTP 状态码选择异常类型与公开说明。

        Args:
            error: 未匹配供应商专用规则的状态异常。

        Returns:
            任务异常类型及可公开的失败说明。

        Raises:
            APIStatusError: 无法从状态码判断是否可重试。
        """
        match error.status_code:
            case 400 | 422:
                return PermanentFailure, "模型请求参数无效。"
            case 401:
                return PermanentFailure, "模型服务认证失败。"
            case 403:
                return PermanentFailure, "模型服务访问权限不足。"
            case 404:
                return PermanentFailure, "模型或服务接口不存在。"
            case 408:
                return TemporaryFailure, "模型服务请求超时。"
            case 409:
                return TemporaryFailure, "模型服务请求冲突。"
            case 429:
                return TemporaryFailure, "模型服务暂时限流。"
            case status if 500 <= status < 600:
                return TemporaryFailure, "模型服务内部异常。"
            case _:
                raise error
