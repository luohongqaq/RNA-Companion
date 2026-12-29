"""定义模型调用的公共消息、请求、用量和响应。

业务模块按顺序组织消息并选择生成参数。厂商适配器负责协议转换，返回正文、
结束原因和实际报告的用量。正文为空时也保留响应，供业务模块先记用量再校验。
"""

from dataclasses import dataclass
from math import isfinite
from typing import Any


@dataclass(frozen=True)
class LlmToolCall:
    """模型在单次响应中提出的单个工具调用。

    Attributes:
        id: 协议层的调用标识，用于和后续 `tool` 角色消息配对。
        name: 被调用的工具名称。
        arguments: 原始参数 JSON 字符串。
    """

    id: str
    name: str
    arguments: str

    def __post_init__(self) -> None:
        """校验调用标识、工具名和参数字符串类型。"""
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("工具调用标识不能为空。")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("工具名称不能为空。")
        if not isinstance(self.arguments, str):
            raise ValueError("工具调用参数必须是字符串。")


@dataclass(frozen=True)
class LlmMessage:
    """对话中的一条消息，支持纯文本、工具调用请求、工具回填结果和思考内容回传。

    Attributes:
        role: 消息角色，如 system、user、assistant 或 tool。
        content: 消息文本正文，允许为空字符串。
        tool_call_id: `tool` 角色消息对应的工具调用标识。
        tool_calls: `assistant` 角色消息附带的工具调用列表。
        reasoning_content: 思考模式下模型产出的推理正文，多轮工具调用时需原样回传。
    """

    role: str
    content: str
    tool_call_id: str | None = None
    tool_calls: tuple[LlmToolCall, ...] = ()
    reasoning_content: str | None = None

    def __post_init__(self) -> None:
        """检查消息角色和文本类型，允许空字符串正文。

        Raises:
            ValueError: 缺少角色、正文不是文本或工具字段非法。
        """
        if not isinstance(self.role, str) or not self.role.strip():
            raise ValueError("消息角色不能为空。")
        if not isinstance(self.content, str):
            raise ValueError("消息正文必须是文本。")
        if self.tool_call_id is not None and (not isinstance(self.tool_call_id, str) or not self.tool_call_id.strip()):
            raise ValueError("工具调用标识必须是非空字符串。")
        if not isinstance(self.tool_calls, tuple) or not all(
            isinstance(call, LlmToolCall) for call in self.tool_calls
        ):
            raise ValueError("tool_calls 必须是 LlmToolCall 元组。")


@dataclass(frozen=True)
class LlmRequest:
    """一次模型请求，未指定的生成参数沿用服务端默认值。

    Attributes:
        model: 请求使用的模型名。
        messages: 按发送顺序排列的消息。
        temperature: 采样温度，具体取值范围由厂商决定。
        max_output_tokens: 单次输出的 token 上限。
        timeout_seconds: 客户端等待本次请求的秒数，None 表示不额外限时。
        reasoning_effort: None 表示沿用默认设置，disabled 表示显式关闭思考，
            其他非空值表示请求的思考强度。
        json_mode: 是否要求模型返回 JSON 对象。
    """

    model: str
    messages: tuple[LlmMessage, ...]
    temperature: float | None = None
    max_output_tokens: int | None = None
    timeout_seconds: float | None = None
    reasoning_effort: str | None = None
    json_mode: bool = True
    tools: tuple[dict[str, Any], ...] = ()

    def __post_init__(self) -> None:
        """检查公共请求字段，厂商支持的参数组合由适配器判断。

        Raises:
            ValueError: 模型名、消息或生成参数不符合公共约定。
        """
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("模型名不能为空。")
        if not isinstance(self.messages, tuple) or not self.messages or not all(
            isinstance(message, LlmMessage) for message in self.messages
        ):
            raise ValueError("模型消息必须是非空的 LlmMessage 元组。")
        if self.temperature is not None and (
            type(self.temperature) not in (int, float) or not isfinite(self.temperature)
        ):
            raise ValueError("采样温度必须是有限数值。")
        if self.max_output_tokens is not None and (
            type(self.max_output_tokens) is not int or self.max_output_tokens <= 0
        ):
            raise ValueError("输出上限必须是正整数。")
        if self.timeout_seconds is not None and (
            type(self.timeout_seconds) not in (int, float)
            or not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0
        ):
            raise ValueError("请求超时必须是有限正数。")
        if self.reasoning_effort is not None and (
            not isinstance(self.reasoning_effort, str) or not self.reasoning_effort.strip()
        ):
            raise ValueError("思考强度必须是非空文本。")
        if type(self.json_mode) is not bool:
            raise ValueError("JSON 模式必须是布尔值。")


@dataclass(frozen=True)
class LlmUsage:
    """模型服务报告的 token 用量，缺失的计数保留为 None，不推算总量。

    Attributes:
        input_tokens: 输入 token 数；未报告时为 None。
        output_tokens: 输出 token 数；未报告时为 None。
        total_tokens: 厂商报告的总 token 数；未报告时为 None。
        cache_hit_tokens: 命中前缀缓存的输入 token 数；未报告时为 None。
        cache_miss_tokens: 未命中前缀缓存的输入 token 数；未报告时为 None。
    """

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cache_hit_tokens: int | None = None
    cache_miss_tokens: int | None = None

    def __post_init__(self) -> None:
        """校验服务端提供的各项计数。

        Raises:
            ValueError: 已提供的用量不是非负整数。
        """
        for count in (self.input_tokens, self.output_tokens, self.total_tokens,
                      self.cache_hit_tokens, self.cache_miss_tokens):
            if count is not None and (type(count) is not int or count < 0):
                raise ValueError("模型用量必须是非负整数。")


@dataclass(frozen=True)
class LlmResponse:
    """模型返回的正文、结束原因和用量，缺少正文时仍可记录调用消耗。

    Attributes:
        model: 厂商响应中实际使用的模型名。
        content: 模型输出的文本正文；空响应时为 None。
        finish_reason: 厂商返回的结束原因标记；缺失时为 None。
        usage: 本次调用报告的 token 用量；未报告时为 None。
    """

    model: str
    content: str | None
    finish_reason: str | None = None
    usage: LlmUsage | None = None
    tool_calls: tuple[LlmToolCall, ...] = ()
    reasoning_content: str | None = None
