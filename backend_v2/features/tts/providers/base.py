"""提供基于 HTTP 协议的语音合成引擎共用基类。

`features/tts/providers/` 下的各 HTTP 引擎适配器（本地 GPT-SoVITS、本地
Style-Bert-VITS2、云端 Qwen3-TTS 等）均继承 `HttpTtsSynthesizer`，统一复用
基地址规范化、超时设置、`httpx.AsyncClient` 连接池生命周期与响应解析辅助方法，
各自子包只专注实现本引擎独有的协议流程与错误分类。
"""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from infrastructure.http_tls import client_tls_context
from shared.errors import TemporaryFailure

from ..synthesizer import TtsSynthesizer

# 本地 HTTP 引擎探活统一使用短超时，避免服务未启动时阻塞设置页状态查询。
LOCAL_HEALTH_CHECK_TIMEOUT_SECONDS = 3.0


class HttpTtsSynthesizer(TtsSynthesizer):
    """基于 `httpx.AsyncClient` 的语音合成引擎公共基类。

    Args:
        base_url: 引擎服务基地址。
        service_label: 用于错误提示的引擎中文名称（如 `"本地 GPT-SoVITS"`）。
        timeout_seconds: 单次请求的超时上限（秒）。
        http_client: 可选外部注入的 `httpx.AsyncClient`（供测试替换传输层）。
        bind_base_url: 自建客户端时是否将 `base_url` 绑定到客户端；需要请求多域名
            （例如云端生成后再下载独立 OSS 域名）时设为 False。
    """

    def __init__(
        self,
        base_url: str,
        *,
        service_label: str,
        timeout_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
        bind_base_url: bool = True,
    ) -> None:
        """校验服务地址并初始化 HTTP 客户端连接池。"""
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url:
            raise ValueError(f"{service_label}服务地址不能为空。")
        self._base_url = cleaned_url
        self._service_label = service_label
        self._timeout_seconds = timeout_seconds
        self._owns_client = http_client is None
        if http_client is not None:
            self._client = http_client
        else:
            host = (urlsplit(cleaned_url).hostname or "").lower()
            is_local = host in {"127.0.0.1", "localhost", "::1"}
            # 本机 TTS 地址直连，避免被 Windows 系统代理（Clash/V2Ray 等）拦截返回 502。
            self._client = httpx.AsyncClient(
                base_url=cleaned_url if bind_base_url else "",
                verify=client_tls_context(),
                timeout=httpx.Timeout(timeout_seconds),
                trust_env=not is_local,
            )

    @property
    def base_url(self) -> str:
        """返回规范化后的引擎服务基地址。"""
        return self._base_url

    async def aclose(self) -> None:
        """释放本适配器自建的 HTTP 客户端连接池。"""
        if self._owns_client:
            await self._client.aclose()

    def _require_non_empty_audio(self, response: httpx.Response) -> bytes:
        """校验响应体包含非空音频字节，为空时抛出可重试的 `TemporaryFailure`。"""
        audio_bytes = response.content
        if not audio_bytes:
            raise TemporaryFailure(
                f"{self._service_label}返回了空音频。",
                error_type="EmptyAudioResponse",
                status_code=response.status_code,
            )
        return audio_bytes

    @staticmethod
    def _extract_media_type(response: httpx.Response, *, fallback: str) -> str:
        """从 HTTP `Content-Type` 响应头提取主 MIME 类型，缺失时使用回退值。"""
        content_type = response.headers.get("content-type", "").split(";")[0].strip()
        return content_type or fallback
