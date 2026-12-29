"""定义记忆模型的调用参数与取值范围。

配置读取后构造参数对象，模型写入器按同一份参数发送请求。
"""

from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class MemoryLlmConfig:
    """一次记忆生成的模型参数，只服务这个适配器。

    Attributes:
        model: 模型名。
        timeout_seconds: 一次生成的预算；None 表示不设上限。
        temperature: 采样温度；None 交给服务端缺省。
        max_output_tokens: 输出上限，含推理 token。
        reasoning_effort: 思考强度；None 沿用服务端默认值。
    """

    model: str
    timeout_seconds: float | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    reasoning_effort: str | None = None

    def __post_init__(self) -> None:
        """校验模型名、超时和输出上限。

        Raises:
            ValueError: 模型名为空、超时不是正数，或输出上限不是正整数。
        """

        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("记忆模型名不能为空。")
        if self.timeout_seconds is not None and (
            not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0
        ):
            raise ValueError("记忆模型的超时必须是正数。")
        if self.max_output_tokens is not None and (
            type(self.max_output_tokens) is not int or self.max_output_tokens <= 0
        ):
            raise ValueError("记忆模型的输出上限必须是正整数。")
