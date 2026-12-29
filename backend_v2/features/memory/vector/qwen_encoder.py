"""通过千问 OpenAI 兼容嵌入接口实现记忆稠密编码器。

按批大小切片请求 `/embeddings`，校验返回向量数量与维度，并将网络抖动与
配额限流归类为可重试故障，把认证和参数错误归类为永久故障。
"""

from collections.abc import Sequence

import httpx

from infrastructure.http_tls import client_tls_context
from shared.errors import PermanentFailure, TemporaryFailure

from .encoder import DenseEncoder


class QwenDenseEncoder(DenseEncoder):
    """调用千问嵌入模型（如 qwen3.7-text-embedding）生成稠密向量。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "qwen3.7-text-embedding",
        dimension: int = 1024,
        batch_size: int = 10,
        timeout_seconds: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """保存网关地址、模型维度与批处理配置。

        Args:
            base_url: OpenAI 兼容模式基础地址（例如 .../compatible-mode/v1）。
            api_key: 千问平台 API 密钥。
            model: 嵌入模型名称。
            dimension: 期望返回的向量维度。
            batch_size: 单次请求最多发送的文本条数。
            timeout_seconds: 单次 HTTP 请求超时时间，单位秒。
            client: 可选的外部异步客户端，供测试或连接复用。
        """
        if not api_key or not api_key.strip():
            raise ValueError("千问嵌入编码器缺少 API 密钥")
        if dimension < 1 or batch_size < 1:
            raise ValueError("嵌入维度和批大小必须为正整数")
        self._endpoint = base_url.rstrip("/") + "/embeddings"
        self._api_key = api_key.strip()
        self._model = model.strip()
        self._dimension = dimension
        self._batch_size = batch_size
        self._owns_client = client is None
        self._client = client if client is not None else httpx.AsyncClient(
            timeout=timeout_seconds, verify=client_tls_context(),
        )

    @property
    def model_version(self) -> str:
        """返回包含模型名和维度的向量空间版本标识。"""
        return f"{self._model}:{self._dimension}"

    @property
    def dimension(self) -> int:
        """返回当前配置的稠密向量维度。"""
        return self._dimension

    async def aclose(self) -> None:
        """释放由本适配器创建的异步 HTTP 客户端。"""
        if self._owns_client:
            await self._client.aclose()

    async def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """批量编码准备入库的文档文本，不附加查询指令。

        Args:
            texts: 待入库的文档文本序列。

        Returns:
            与输入顺序一致的稠密向量列表。
        """
        return await self._encode(texts)

    async def encode_queries(
        self, texts: Sequence[str], *, instruct: str | None = None,
    ) -> list[list[float]]:
        """批量编码检索查询文本，可选按 Qwen3-Embedding 规范附加英文指令。

        Args:
            texts: 检索查询文本序列。
            instruct: 可选的任务指令，留空时原样编码查询文本。

        Returns:
            与输入顺序一致的稠密向量列表。
        """
        if instruct and instruct.strip():
            prefix = instruct.strip()
            prepared = [f"Instruct: {prefix}\nQuery: {text}" for text in texts]
        else:
            prepared = list(texts)
        return await self._encode(prepared)

    async def _encode(self, texts: Sequence[str]) -> list[list[float]]:
        """按批大小切分文本并发起嵌入请求。

        Args:
            texts: 已准备好的输入文本列表。

        Returns:
            按原始顺序拼接好的稠密向量列表。
        """
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = list(texts[start:start + self._batch_size])
            vectors.extend(await self._encode_batch(batch))
        return vectors

    async def _encode_batch(self, batch: list[str]) -> list[list[float]]:
        """发送单批文本到 `/embeddings` 并校验响应维度和顺序。

        Args:
            batch: 长度不超过批上限的文本列表。

        Returns:
            与输入顺序一致的稠密向量列表。

        Raises:
            TemporaryFailure: 网络故障、超时、限流或服务端错误。
            PermanentFailure: 鉴权失败、参数错误或响应结构与维度异常。
        """
        payload = {
            "model": self._model,
            "input": batch,
            "dimensions": self._dimension,
            "encoding_format": "float",
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            response = await self._client.post(self._endpoint, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise TemporaryFailure("嵌入模型请求超时", error_type="EmbeddingTimeout") from exc
        except httpx.HTTPError as exc:
            raise TemporaryFailure(f"嵌入模型网络异常：{type(exc).__name__}", error_type="EmbeddingNetworkError") from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise TemporaryFailure(
                f"嵌入模型服务暂时不可用（HTTP {response.status_code}）",
                error_type="EmbeddingServiceUnavailable",
            )
        if response.status_code >= 400:
            raise PermanentFailure(
                f"嵌入模型请求被拒绝（HTTP {response.status_code}）",
                error_type="EmbeddingRequestRejected",
            )

        try:
            body = response.json()
            items = body["data"]
            if not isinstance(items, list) or len(items) != len(batch):
                raise ValueError("返回向量数量与输入条数不一致")
            ordered = sorted(items, key=lambda item: item["index"])
            result: list[list[float]] = []
            for expected_index, item in enumerate(ordered):
                if item["index"] != expected_index:
                    raise ValueError("返回向量下标不连续")
                vector = item["embedding"]
                if not isinstance(vector, list) or len(vector) != self._dimension:
                    raise ValueError(f"向量维度应为 {self._dimension}")
                result.append([float(value) for value in vector])
            return result
        except (KeyError, TypeError, ValueError) as exc:
            raise PermanentFailure(f"嵌入模型返回格式无效：{exc}", error_type="EmbeddingInvalidResponse") from exc
