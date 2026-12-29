"""转换 OpenAI 兼容网关的聊天请求、响应和错误码。

从第一条候选提取正文，单独读取用量。兼容厂商可只覆盖存在协议差异的部分。
"""

from typing import Any

from openai.types.chat import ChatCompletion

from shared.errors import PermanentFailure
from shared.llm import LlmMessage, LlmRequest, LlmResponse, LlmToolCall, LlmUsage

from .base import FailureRule, LlmProviderAdapter


class OpenAICompatibleAdapter(LlmProviderAdapter):
    """处理兼容网关共用的聊天协议。"""

    def build_request(self, request: LlmRequest) -> dict[str, Any]:
        """转换消息与生成参数，超时设置留给客户端。

        Args:
            request: 公共请求，未指定的参数沿用服务端默认值。

        Returns:
            聊天补全接口的关键字参数。
        """
        params: dict[str, Any] = {
            "model": request.model,
            "messages": [self._serialize_message(msg) for msg in request.messages],
        }
        if request.tools:
            params["tools"] = list(request.tools)
        elif request.json_mode:
            params["response_format"] = {"type": "json_object"}
        if request.temperature is not None:
            params["temperature"] = request.temperature
        if request.max_output_tokens is not None:
            params["max_tokens"] = request.max_output_tokens
        if request.reasoning_effort is not None:
            params.update(self._reasoning_params(request.model, request.reasoning_effort))
        return params

    def _reasoning_params(self, model: str, effort: str) -> dict[str, Any]:
        """转换显式指定的思考设置。

        Gemma 4 本地部署（vLLM / llama.cpp）通过 `chat_template_kwargs.enable_thinking`
        控制思考开关；其余 OpenAI 兼容模型沿用标准 `reasoning_effort`。

        Args:
            model: 供厂商实现判断能力的模型名。
            effort: 请求的思考强度或 disabled。

        Returns:
            兼容接口的思考参数。
        """
        if self._is_gemma_model(model):
            if effort == "disabled":
                return {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
            return {
                "extra_body": {"chat_template_kwargs": {"enable_thinking": True}},
                "reasoning_effort": effort,
            }
        return {"reasoning_effort": "none" if effort == "disabled" else effort}

    @staticmethod
    def _is_gemma_model(model: str) -> bool:
        """按模型名最后一段前缀识别 Gemma 系列模型。

        Args:
            model: 原始模型名，允许包含厂商或命名空间前缀（如 `google/gemma-4-27b`）。

        Returns:
            模型名以 `gemma` 开头时返回 True。
        """
        return model.strip().rsplit("/", 1)[-1].lower().startswith("gemma")

    def parse_response(self, response: ChatCompletion, model: str) -> LlmResponse:
        """提取首条候选与用量，即使没有候选也保留已报告的消耗。

        Args:
            response: SDK 返回的聊天补全响应。
            model: 请求使用的模型名，保持与任务配置一致。

        Returns:
            正文、结束原因和可用的计数。
        """
        choice = response.choices[0] if response.choices else None
        message = choice.message if choice else None
        content = message.content if message else None
        raw_reasoning = getattr(message, "reasoning_content", None) if message else None
        reasoning_content = raw_reasoning if isinstance(raw_reasoning, str) else None
        tool_calls = self._parse_tool_calls(getattr(message, "tool_calls", None) if message else None)
        usage = getattr(response, "usage", None)
        # DeepSeek 直接返回命中和未命中数，兼容接口也可能只在输入明细里报告命中数。
        hit = getattr(usage, "prompt_cache_hit_tokens", None)
        if hit is None:
            details = getattr(usage, "prompt_tokens_details", None)
            hit = details.get("cached_tokens") if isinstance(details, dict) else getattr(details, "cached_tokens", None)
        return LlmResponse(
            model=model,
            content=content if isinstance(content, str) else None,
            finish_reason=getattr(choice, "finish_reason", None),
            usage=LlmUsage(
                input_tokens=OpenAICompatibleAdapter._token_count(getattr(usage, "prompt_tokens", None)),
                output_tokens=OpenAICompatibleAdapter._token_count(getattr(usage, "completion_tokens", None)),
                total_tokens=OpenAICompatibleAdapter._token_count(getattr(usage, "total_tokens", None)),
                cache_hit_tokens=OpenAICompatibleAdapter._token_count(hit),
                cache_miss_tokens=OpenAICompatibleAdapter._token_count(getattr(usage, "prompt_cache_miss_tokens", None)),
            ) if usage is not None else None,
            tool_calls=tool_calls,
            reasoning_content=reasoning_content,
        )

    @staticmethod
    def _serialize_message(message: LlmMessage) -> dict[str, Any]:
        """将公共消息转换为 OpenAI 兼容协议的消息字典（含工具调用与思考内容）。

        Args:
            message: 公共消息对象。

        Returns:
            可直接传给 SDK 的消息字典。
        """
        payload: dict[str, Any] = {"role": message.role, "content": message.content}
        if message.tool_call_id is not None:
            payload["tool_call_id"] = message.tool_call_id
        if message.tool_calls:
            payload["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in message.tool_calls
            ]
        if message.reasoning_content is not None:
            payload["reasoning_content"] = message.reasoning_content
        return payload

    @staticmethod
    def _parse_tool_calls(raw_tool_calls: object) -> tuple[LlmToolCall, ...]:
        """从 SDK 响应中提取标准的工具调用列表。

        Args:
            raw_tool_calls: 厂商返回的 `message.tool_calls` 列表或 None。

        Returns:
            规范化的 `LlmToolCall` 元组。
        """
        if not raw_tool_calls or not isinstance(raw_tool_calls, (list, tuple)):
            return ()
        parsed: list[LlmToolCall] = []
        for item in raw_tool_calls:
            call_id = getattr(item, "id", None)
            function = getattr(item, "function", None)
            name = getattr(function, "name", None) if function is not None else None
            arguments = getattr(function, "arguments", None) if function is not None else None
            if isinstance(call_id, str) and isinstance(name, str) and isinstance(arguments, str):
                parsed.append(LlmToolCall(id=call_id, name=name, arguments=arguments))
        return tuple(parsed)

    def classify_failure(self, code: str | None) -> FailureRule | None:
        """识别额度耗尽和模型不存在等明确错误。

        Args:
            code: 规范化的供应商错误码。

        Returns:
            命中的处理规则，其他错误交给 HTTP 分类。
        """
        match code:
            case "insufficient_quota" | "insufficient_balance":
                return PermanentFailure, "模型服务可用额度不足。"
            case "model_not_found":
                return PermanentFailure, "请求的模型不存在。"
            case _:
                return None

    @staticmethod
    def _token_count(value: object) -> int | None:
        """过滤网关返回的异常计数，避免影响正文和其他可用计数。

        Args:
            value: 供应商原始计数。

        Returns:
            非负整数，未提供或无效时返回 None。
        """
        return value if type(value) is int and value >= 0 else None
