"""转换智谱模型的思考参数并识别专属错误码。

同为 HTTP 429，账户欠费和短时限流需要不同的处理。其余错误沿用兼容网关规则。
"""

from typing import Any

from shared.errors import PermanentFailure, TemporaryFailure

from .base import FailureRule
from .openai_compatible import OpenAICompatibleAdapter


class ZhipuAdapter(OpenAICompatibleAdapter):
    """沿用兼容网关的消息和响应格式，处理智谱专有规则。"""

    def _reasoning_params(self, model: str, effort: str) -> dict[str, Any]:
        """为支持关闭思考的智谱模型生成扩展参数。

        Args:
            model: 本次请求使用的模型名。
            effort: 显式指定的思考设置。

        Returns:
            思考强度或关闭思考的请求参数。

        Raises:
            PermanentFailure: 指定型号不支持关闭思考。
        """
        if effort != "disabled":
            return super()._reasoning_params(model, effort)
        if model.lower() in {"glm-5.4", "glm-5.3", "glm-5.3-flash", "glm-5.3-flashx"}:
            raise PermanentFailure("当前模型不支持关闭思考。", model=model)
        return {"extra_body": {"thinking": {"type": "disabled"}}}

    def classify_failure(self, code: str | None) -> FailureRule | None:
        """优先匹配智谱错误码。

        Args:
            code: 规范化的供应商错误码。

        Returns:
            智谱或兼容网关的处理规则，均未命中时返回 None。
        """
        match code:
            case "1113" | "1309":
                return PermanentFailure, "模型服务余额不足或套餐已到期。"
            case "1302" | "1305" | "1308":
                return TemporaryFailure, "模型服务暂时限流。"
            case "1211":
                return PermanentFailure, "请求的模型不存在。"
            case _:
                return super().classify_failure(code)
