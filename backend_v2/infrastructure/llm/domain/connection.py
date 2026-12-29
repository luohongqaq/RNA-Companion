"""保存模型连接配置。

客户端工厂按连接复用客户端，并依据厂商标识选择适配器。
"""

from dataclasses import dataclass

from pydantic import SecretStr


@dataclass(frozen=True)
class LlmConnection:
    """一个 LLM 服务的地址与密钥。

    Attributes:
        base_url: 服务地址。
        api_key: 密钥；打印对象时不会露出明文。
        provider: 厂商标识，未设置时兼容旧连接的地址选择规则。
    """

    base_url: str
    api_key: SecretStr
    provider: str | None = None
