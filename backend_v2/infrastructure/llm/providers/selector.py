"""根据厂商标识和网关地址选择模型适配器。

优先使用显式厂商标识，兼容旧连接时才检查主机名。具体厂商规则留在各自的实现中。
"""

from .base import LlmProviderAdapter
from .openai_compatible import OpenAICompatibleAdapter
from .siliconflow import SiliconFlowAdapter
from .zhipu import ZhipuAdapter


def select_provider(provider: str | None, host: str | None) -> LlmProviderAdapter:
    """选择本次连接对应的适配器。

    Args:
        provider: 显式厂商标识，旧配置为 None。
        host: 网关主机名，不含路径和端口。

    Returns:
        对应的厂商适配器。

    Raises:
        ValueError: 显式指定了未支持的厂商。
    """
    match provider:
        case "siliconflow":
            return SiliconFlowAdapter()
        case "zhipu":
            return ZhipuAdapter()
        case "openai_compatible":
            return OpenAICompatibleAdapter()
        case None:
            if host == "api.siliconflow.com":
                return SiliconFlowAdapter()
            return ZhipuAdapter() if host == "open.bigmodel.cn" else OpenAICompatibleAdapter()
        case _:
            raise ValueError("未支持的模型服务厂商。")
