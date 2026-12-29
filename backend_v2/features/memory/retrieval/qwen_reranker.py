"""通过千问兼容重排接口实现记忆候选精排。

默认指令由 prompts/event_rerank.py 管理，按单次请求内相对排名截断，不设固定分数线。
遇到网络抖动或限流归类为可重试故障，认证或参数错误归类为永久故障。
"""

import math
from collections.abc import Sequence

import httpx

from infrastructure.http_tls import client_tls_context
from shared.errors import PermanentFailure, TemporaryFailure

from ..domain.retrieval import RerankCandidate, RerankResult
from ..prompts.event_rerank import DEFAULT_EVENT_RERANK_INSTRUCT
from .reranker import Reranker


class QwenReranker(Reranker):
    """调用千问文本重排接口（如 qwen3.7-text-rerank）对历史候选精排。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "qwen3.7-text-rerank",
        default_instruct: str | None = DEFAULT_EVENT_RERANK_INSTRUCT,
        timeout_seconds: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """保存重排接口地址、模型与默认任务指令。

        Args:
            base_url: 千问网关地址（支持传入 .../compatible-mode/v1 或完整 reranks 地址）。
            api_key: 千问平台 API 密钥。
            model: 重排模型名称。
            default_instruct: 调用方未指定指令时使用的默认英文指令。
            timeout_seconds: 单次 HTTP 请求超时时间，单位秒。
            client: 可选的外部异步客户端，供测试或连接复用。
        """
        if not api_key or not api_key.strip():
            raise ValueError("千问重排器缺少 API 密钥")
        self._endpoint = self._resolve_endpoint(base_url)
        self._api_key = api_key.strip()
        self._model = model.strip()
        self._default_instruct = default_instruct
        self._owns_client = client is None
        self._client = client if client is not None else httpx.AsyncClient(
            timeout=timeout_seconds, verify=client_tls_context(),
        )

    @staticmethod
    def _resolve_endpoint(base_url: str) -> str:
        """把公共网关地址规范化为千问兼容重排端点。

        Args:
            base_url: 配置中的千问 API 基础地址或完整重排地址。

        Returns:
            可直接 POST 的 `/compatible-api/v1/reranks` 完整地址。
        """
        cleaned = base_url.strip().rstrip("/")
        if cleaned.endswith("/reranks"):
            return cleaned
        origin = cleaned.split("/compatible-mode")[0].rstrip("/")
        return f"{origin}/compatible-api/v1/reranks"

    async def aclose(self) -> None:
        """释放由本适配器创建的异步 HTTP 客户端。"""
        if self._owns_client:
            await self._client.aclose()

    async def rerank(
        self,
        query: str,
        candidates: Sequence[RerankCandidate],
        *,
        top_n: int,
        instruct: str | None = None,
    ) -> tuple[RerankResult, ...]:
        """调用千问重排模型按相关性排序并截取前 top_n 项。

        Args:
            query: 新事件卡的精简检索文本。
            candidates: 已核对正式版本的历史候选列表。
            top_n: 最多返回条数。
            instruct: 可选的重排任务指令，None 时使用默认事件指令。

        Returns:
            按重排相关性降序、标识升序排列的结果元组。

        Raises:
            TemporaryFailure: 网络故障、超时、限流或服务端暂时错误。
            PermanentFailure: 鉴权失败、参数错误或返回下标异常。
        """
        if not candidates or top_n <= 0:
            return ()
        if len(candidates) == 1:
            only = candidates[0]
            return (RerankResult(only.candidate_id, only.dense_score),)
        limit = min(top_n, len(candidates))
        effective_instruct = self._default_instruct if instruct is None else instruct
        payload: dict[str, object] = {
            "model": self._model,
            "query": query,
            "documents": [item.text for item in candidates],
            "top_n": limit,
        }
        if effective_instruct and effective_instruct.strip():
            payload["instruct"] = effective_instruct.strip()
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            response = await self._client.post(self._endpoint, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise TemporaryFailure("重排模型请求超时", error_type="RerankTimeout") from exc
        except httpx.HTTPError as exc:
            raise TemporaryFailure(f"重排模型网络异常：{type(exc).__name__}", error_type="RerankNetworkError") from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise TemporaryFailure(
                f"重排模型服务暂时不可用（HTTP {response.status_code}）",
                error_type="RerankServiceUnavailable",
            )
        if response.status_code >= 400:
            raise PermanentFailure(
                f"重排模型请求被拒绝（HTTP {response.status_code}）",
                error_type="RerankRequestRejected",
            )

        try:
            body = response.json()
            rows = body["results"] if "results" in body else body["output"]["results"]
            if not isinstance(rows, list) or not rows:
                raise ValueError("重排结果不是非空数组")
            seen: set[int] = set()
            ranked: list[tuple[float, str]] = []
            for row in rows:
                idx = row["index"]
                if type(idx) is not int or not 0 <= idx < len(candidates) or idx in seen:
                    raise ValueError(f"重排下标无效或重复：{idx!r}")
                score = float(row["relevance_score"])
                if not math.isfinite(score):
                    raise ValueError(f"重排分数不是有限数值：{score!r}")
                seen.add(idx)
                ranked.append((score, candidates[idx].candidate_id))
            ranked.sort(key=lambda item: (-item[0], item[1]))
            return tuple(RerankResult(candidate_id, score) for score, candidate_id in ranked[:limit])
        except (KeyError, TypeError, ValueError) as exc:
            raise PermanentFailure(f"重排模型返回格式无效：{exc}", error_type="RerankInvalidResponse") from exc
