"""定义模型厂商的请求、响应和错误码适配接口。

公共客户端负责发送请求和控制超时。适配器转换字段并识别厂商错误码，
正文的业务校验由调用模块负责。
"""

from abc import ABC, abstractmethod
from typing import Any

from shared.errors import JobExecutionError
from shared.llm import LlmRequest, LlmResponse


FailureRule = tuple[type[JobExecutionError], str]


class LlmProviderAdapter(ABC):
    """封装不同模型服务的协议差异。"""

    @abstractmethod
    def build_request(self, request: LlmRequest) -> dict[str, Any]:
        """构建一次非流式模型请求。

        Args:
            request: 业务模块准备的消息和生成参数。

        Returns:
            可直接传给 SDK 的请求参数。
        """

    @abstractmethod
    def parse_response(self, response: Any, model: str) -> LlmResponse:
        """提取正文、结束原因和用量。

        Args:
            response: SDK 返回的非流式响应。
            model: 请求指定的模型名。

        Returns:
            保留缺失字段语义的公共响应。
        """

    @abstractmethod
    def classify_failure(self, code: str | None) -> FailureRule | None:
        """识别厂商明确给出的错误码。

        Args:
            code: 规范化的供应商错误码，缺失时为空。

        Returns:
            异常类型和公开说明，未识别时返回 None。
        """
