"""处理硅基流动国际版托管模型的聊天参数。

客户端工厂按网关选择此适配器。消息、JSON 模式、响应和错误处理沿用兼容协议，
不影响本地 Gemma 的聊天模板或独立的向量化、重排客户端。
"""

from typing import Any

from .openai_compatible import OpenAICompatibleAdapter


class SiliconFlowAdapter(OpenAICompatibleAdapter):
    """仅对已核对的托管型号调整请求字段。"""

    GEMMA_26B = "google/gemma-4-26B-A4B-it"

    def _reasoning_params(self, model: str, effort: str) -> dict[str, Any]:
        """国际版 Gemma 通过顶层布尔字段控制思考，不传本地模板参数。"""
        if model.strip().lower() == self.GEMMA_26B.lower():
            return {"extra_body": {"enable_thinking": effort != "disabled"}}
        return super()._reasoning_params(model, effort)
