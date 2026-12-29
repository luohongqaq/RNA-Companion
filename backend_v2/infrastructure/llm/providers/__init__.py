"""公开模型厂商适配器及选择入口。

选择规则由 selector 管理，请求和响应转换由对应厂商的适配器实现。
"""

from .base import LlmProviderAdapter
from .openai_compatible import OpenAICompatibleAdapter
from .selector import select_provider
from .siliconflow import SiliconFlowAdapter
from .zhipu import ZhipuAdapter

__all__ = [
    "LlmProviderAdapter", "OpenAICompatibleAdapter", "SiliconFlowAdapter",
    "ZhipuAdapter", "select_provider",
]
