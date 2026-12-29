"""公开模型调用的公共数据类型。

业务模块和基础设施共用这些类型，定义与校验集中在 domain.llm。
"""

from .domain.llm import LlmMessage, LlmRequest, LlmResponse, LlmToolCall, LlmUsage

__all__ = ["LlmMessage", "LlmRequest", "LlmResponse", "LlmToolCall", "LlmUsage"]
