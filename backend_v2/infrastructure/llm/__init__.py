"""提供模型连接、客户端工厂与请求失败分类器。

适配器从包根取得公共能力，任务重试和失败记录仍由各业务模块处理。
"""

from .chat_client import LlmChatClient
from .client_factory import LlmClientFactory
from .domain.connection import LlmConnection
from .failure_classifier import LlmFailureClassifier
from .providers import LlmProviderAdapter

__all__ = ["LlmChatClient", "LlmClientFactory", "LlmConnection", "LlmFailureClassifier", "LlmProviderAdapter"]
