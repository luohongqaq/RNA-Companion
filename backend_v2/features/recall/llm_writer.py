"""基于基础设施 `LlmChatClient` 实现在线记忆召回各阶段的模型调用。

本文件是 `features/recall` 唯一的模型客户端适配器，统一承载首轮预检索查询生成、
多步选材探索、强制交卷与最终总结的模型调用，与其他模块的 `llm_writer.py` 命名保持一致。
"""

from __future__ import annotations

import asyncio
import json
import time

from infrastructure.llm import LlmChatClient
from shared.llm import LlmMessage, LlmRequest, LlmResponse

from .branches.memory.domain.preparation import PreflightQueryInput, QuerySource, RecallQueryRecord
from .domain.selection import SelectionStepInput, SelectionStepResponse
from .domain.summary import RecallSummaryInput, RecallSummaryResponse
from .diagnostics import logger
from .writer import RecallWriter


class LlmRecallWriter(RecallWriter):
    """在线记忆召回的模型客户端适配器实现。"""

    def __init__(
        self,
        client: LlmChatClient,
        *,
        model: str,
        temperature: float = 0.0,
        preflight_client: LlmChatClient | None = None,
        preflight_model: str | None = None,
        preflight_max_output_tokens: int = 1024,
        preflight_reasoning_effort: str | None = "low",
        selection_client: LlmChatClient | None = None,
        selection_model: str | None = None,
        selection_max_output_tokens: int = 4096,
        selection_reasoning_effort: str | None = "low",
        summary_client: LlmChatClient | None = None,
        summary_model: str | None = None,
        summary_max_output_tokens: int = 4096,
        summary_reasoning_effort: str | None = "low",
    ) -> None:
        """绑定底层模型客户端与默认生成参数，支持三阶段分别指定客户端、模型与思考强度。

        Args:
            client: 默认模型客户端；各阶段未单独指定客户端时复用该实例。
            model: 默认模型标识；各阶段未单独指定模型时复用该名称。
            temperature: 默认采样温度，首轮查询默认 0.0 保证输出稳定。
            preflight_client: 首轮预查询专用客户端，缺省时复用 `client`。
            preflight_model: 首轮预查询专用模型标识，缺省时复用 `model`。
            preflight_max_output_tokens: 首轮查询生成的最大输出 Token 数（含思考），默认 1024。
            preflight_reasoning_effort: 首轮查询生成的思考强度，默认 `low`。
            selection_client: 选材探索阶段专用客户端，缺省时复用 `client`。
            selection_model: 选材探索阶段专用模型标识，缺省时复用 `model`。
            selection_max_output_tokens: 选材单步响应的最大输出 Token 数，默认 4096。
            selection_reasoning_effort: 选材探索阶段的思考强度，默认 `low`。
            summary_client: 最终总结专用客户端，缺省时复用 `client`。
            summary_model: 最终总结专用模型标识，缺省时复用 `model`。
            summary_max_output_tokens: 最终总结输出的最大 Token 数（含思考），默认 4096。
            summary_reasoning_effort: 最终总结阶段的思考强度，默认 `low`。
        """
        self._client = client
        self._model = model
        self._temperature = temperature
        self._preflight_client = preflight_client or client
        self._preflight_model = preflight_model or model
        self._preflight_max_output_tokens = preflight_max_output_tokens
        self._preflight_reasoning_effort = preflight_reasoning_effort
        self._selection_client = selection_client or client
        self._selection_model = selection_model or model
        self._selection_max_output_tokens = selection_max_output_tokens
        self._selection_reasoning_effort = selection_reasoning_effort
        self._summary_client = summary_client or client
        self._summary_model = summary_model or model
        self._summary_max_output_tokens = summary_max_output_tokens
        self._summary_reasoning_effort = summary_reasoning_effort

    async def generate_preflight_query(
        self, preflight_query_input: PreflightQueryInput,
    ) -> RecallQueryRecord:
        """在指定超时内请求模型生成首轮预检索查询词并严格解析 JSON。

        Args:
            preflight_query_input: 包含渲染后提示词、完整对话上下文和超时秒数的输入。

        Returns:
            `QuerySource.MODEL` 的 `RecallQueryRecord`（`query` 为字符串或 `None`）。

        Raises:
            TimeoutError: 模型请求超过配置时限。
            ValueError: 模型未正常结束或返回不是 `{"query": str | None}` 格式。
        """
        request = LlmRequest(
            model=self._preflight_model,
            messages=(
                LlmMessage("system", preflight_query_input.system_prompt),
                LlmMessage("user", json.dumps(preflight_query_input.payload, ensure_ascii=False)),
            ),
            temperature=self._temperature,
            max_output_tokens=self._preflight_max_output_tokens,
            timeout_seconds=preflight_query_input.timeout_seconds,
            reasoning_effort=self._preflight_reasoning_effort,
        )
        response = await self._generate("preflight", self._preflight_client, request)
        if response.finish_reason != "stop":
            raise ValueError(f"首轮查询生成未完整结束（finish_reason={response.finish_reason!r}）。")

        parsed = self._parse_preflight_query_json(response.content)
        return RecallQueryRecord(query=parsed, source=QuerySource.MODEL)

    async def request_selection_step(
        self, step_input: SelectionStepInput,
    ) -> SelectionStepResponse:
        """发送带工具声明的选材请求，保留模型正文、思考内容与工具调用列表。

        Args:
            step_input: 包含对话消息历史、工具声明与可选超时秒数的输入对象。

        Returns:
            结构化的单步模型响应。
        """
        request = LlmRequest(
            model=self._selection_model,
            messages=step_input.messages,
            max_output_tokens=self._selection_max_output_tokens,
            timeout_seconds=step_input.timeout_seconds,
            reasoning_effort=self._selection_reasoning_effort,
            json_mode=False,
            tools=step_input.tools,
        )
        response = await self._generate("selection", self._selection_client, request)

        return SelectionStepResponse(
            assistant_text=response.content or "",
            reasoning_content=response.reasoning_content,
            tool_calls=response.tool_calls,
            finish_reason=response.finish_reason,
        )

    async def generate_summary(
        self, summary_input: RecallSummaryInput,
    ) -> RecallSummaryResponse:
        """在可选防挂死安全超时内发送正式记忆材料并取得独立总结模型的输出。

        Args:
            summary_input: 包含系统提示词、正式记忆材料、可选安全超时与纠错轮次的消息列表。

        Returns:
            包含原始总结正文和 `finish_reason` 的 `RecallSummaryResponse`。
        """
        request = LlmRequest(
            model=self._summary_model,
            messages=summary_input.messages,
            temperature=self._temperature,
            max_output_tokens=self._summary_max_output_tokens,
            timeout_seconds=summary_input.timeout_seconds,
            reasoning_effort=self._summary_reasoning_effort,
            json_mode=False,
        )
        response = await self._generate("summary", self._summary_client, request)
        return RecallSummaryResponse(
            content=response.content or "",
            finish_reason=response.finish_reason,
        )

    @staticmethod
    async def _generate(stage: str, client: LlmChatClient, request: LlmRequest) -> LlmResponse:
        """记录失败分类并透传异常，恢复策略交给当前阶段。

        Args:
            stage: 请求所属阶段。
            client: 阶段专用客户端。
            request: 带调用上限的请求。

        Returns:
            适配后的模型响应。
        """
        started_at = time.monotonic()
        try:
            async with asyncio.timeout(request.timeout_seconds):
                response = await client.generate(request)
        except asyncio.CancelledError:
            # 总预算截止和主动取消由设置时限的上层区分。
            logger.info(
                "recall.llm_cancelled stage=%s model=%s duration_ms=%.0f",
                stage, request.model, (time.monotonic() - started_at) * 1000,
            )
            raise
        except Exception as exc:
            # 不记录可能包含私密输入的供应商原文。
            logger.warning(
                "recall.llm_failed stage=%s model=%s limit_s=%s duration_ms=%.0f "
                "failure=%s error_type=%s status_code=%s provider_code=%s location=%s",
                stage, request.model, request.timeout_seconds, (time.monotonic() - started_at) * 1000,
                type(exc).__name__, getattr(exc, "error_type", None) or type(exc).__name__,
                getattr(exc, "status_code", None), getattr(exc, "provider_code", None),
                logger.location(exc),
            )
            raise
        LlmRecallWriter._log_usage(stage, request, response, started_at)
        return response

    @staticmethod
    def _log_usage(stage: str, request: LlmRequest, response: LlmResponse, started_at: float) -> None:
        """记录单次召回模型调用的输入规模、Token 用量与耗时。

        Args:
            stage: 调用阶段名（`preflight` / `selection` / `summary`）。
            request: 发出的公共模型请求。
            response: 模型返回的响应对象。
            started_at: 本次模型调用开始时的单调时钟。
        """
        usage = response.usage
        duration_ms = (time.monotonic() - started_at) * 1000
        logger.info(
            "recall.llm_usage stage=%s model=%s messages=%s prompt_tokens=%s completion_tokens=%s "
            "finish_reason=%s duration_ms=%.0f",
            stage,
            response.model,
            len(request.messages),
            usage.input_tokens if usage else None,
            usage.output_tokens if usage else None,
            response.finish_reason,
            duration_ms,
        )

    @staticmethod
    def _parse_preflight_query_json(raw_content: str) -> str | None:
        """解析模型返回的唯一字段 JSON `{"query": str | None}`。

        Args:
            raw_content: 模型输出的原始文本。

        Returns:
            去除首尾空白的查询字符串，或显式跳过预检索的 `None`。

        Raises:
            ValueError: JSON 无法解析、字段不匹配或值类型非法。
        """
        try:
            data = json.loads(raw_content)
        except (TypeError, ValueError) as exc:
            raise ValueError("首轮查询生成输出不是合法 JSON。") from exc

        if not isinstance(data, dict) or set(data.keys()) != {"query"}:
            raise ValueError("首轮查询生成 JSON 必须且只能包含唯一的 query 字段。")

        value = data["query"]
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("query 字段必须为字符串或 null。")

        cleaned = value.strip()
        if not cleaned:
            raise ValueError("query 字段不能为空白字符串。")
        return cleaned
