"""对接阿里云百炼（DashScope）云端 Qwen3-TTS 接口的语音合成适配器。

本适配器继承 `HttpTtsSynthesizer`，通过百炼原生多模态生成端点
`POST /services/aigc/multimodal-generation/generation` 触发语音合成，获取
24 小时有效的临时 OSS 音频链接后立即下载原始音频字节，再交由 `SpeechService`
永久落盘缓存。健康检查仅核验密钥是否已配置，避免产生无效计费调用。
"""

from __future__ import annotations

from urllib.parse import urlparse

import httpx

from contracts.tts import QwenCloudVoiceConfig, TtsProvider
from shared.errors import InvalidInputError, ServiceUnavailable, TemporaryFailure

from ...domain.synthesis import SynthesisRequest, SynthesizedAudio
from ..base import HttpTtsSynthesizer

_MULTIMODAL_GENERATION_PATH = "/services/aigc/multimodal-generation/generation"
_SPEECH_SYNTHESIZER_PATH = "/services/audio/tts/SpeechSynthesizer"
_MEDIA_TYPE_TO_EXT = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/ogg": "ogg",
    "audio/aac": "aac",
}
_EXT_TO_MEDIA_TYPE = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "aac": "audio/aac",
}


class QwenCloudSynthesizer(HttpTtsSynthesizer):
    """阿里云百炼云端 Qwen3-TTS 适配器。

    Args:
        base_url: 百炼原生 API 基地址（默认 `https://dashscope.aliyuncs.com/api/v1`）。
        api_key: 百炼鉴权密钥；为 None 时注册但标记为不可用，调用合成时明确提示缺密钥。
        timeout_seconds: 单次合成或下载音频的超时上限（秒）。
        http_client: 可选外部注入的 `httpx.AsyncClient`（供测试替换传输层）。
    """

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """初始化百炼云端 TTS 客户端参数与连接池。"""
        super().__init__(
            base_url,
            service_label="云端 Qwen-TTS",
            timeout_seconds=timeout_seconds,
            http_client=http_client,
            bind_base_url=False,
        )
        cleaned_key = api_key.strip() if isinstance(api_key, str) else None
        self._api_key = cleaned_key or None

    @property
    def provider(self) -> TtsProvider:
        """返回云端 Qwen-TTS 引擎标识。"""
        return TtsProvider.QWEN_CLOUD

    @property
    def display_name(self) -> str:
        """返回面向界面展示的引擎名称。"""
        return "Qwen-TTS（云端）"

    @property
    def is_local(self) -> bool:
        """云端托管引擎返回 False。"""
        return False

    async def synthesize(self, request: SynthesisRequest) -> SynthesizedAudio:
        """调用云端 Qwen3-TTS 生成音频并立即下载完整字节流。

        Args:
            request: 统一语音合成请求，其 `provider_config` 必须为 `QwenCloudVoiceConfig`。

        Returns:
            包含原始音频字节、MIME 类型与文件扩展名的音频对象。

        Raises:
            InvalidInputError: 专属配置类型不匹配或百炼拒绝业务参数（HTTP 4xx）。
            ServiceUnavailable: 未配置 API Key 或云端鉴权失败（HTTP 401/403）。
            TemporaryFailure: 网络异常、限流（429）、服务端 5xx、响应缺链接或下载失败。
        """
        if not isinstance(request.provider_config, QwenCloudVoiceConfig):
            raise InvalidInputError("QwenCloudSynthesizer 仅接受 QwenCloudVoiceConfig。")
        if self._api_key is None:
            raise ServiceUnavailable(
                "云端 Qwen-TTS 未配置 API Key，请设置 RNA_V2_TTS_QWEN_API_KEY 或 QWEN_API_KEY。"
            )

        # 1. 按模型系列选择对应的百炼端点，请求合成并取得临时 OSS 音频链接。
        endpoint_path = (
            _SPEECH_SYNTHESIZER_PATH
            if request.provider_config.uses_speech_synthesizer_endpoint
            else _MULTIMODAL_GENERATION_PATH
        )
        payload = request.provider_config.build_tts_payload(
            text=request.speech_text,
            emotion=request.emotion,
        )
        audio_url = await self._request_audio_url(endpoint_path, payload)

        # 2. 立即拉取 OSS 音频字节（不附带百炼 Authorization 头，避免向第三方对象存储泄露密钥）。
        return await self._download_audio(audio_url)

    async def health_check(self) -> bool:
        """检查是否已配置云端 API Key；不向百炼发送计费探测请求。"""
        return self._api_key is not None

    async def _request_audio_url(self, endpoint_path: str, payload: dict[str, object]) -> str:
        """请求百炼合成接口并解析返回的临时音频下载地址。"""
        url = f"{self._base_url}{endpoint_path}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            response = await self._client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise TemporaryFailure(
                f"云端 Qwen-TTS 合成请求超时（{self._timeout_seconds:g}s）。",
                error_type="TimeoutError",
            ) from exc
        except httpx.RequestError as exc:
            raise TemporaryFailure(
                f"无法连接云端 Qwen-TTS 服务（{self._base_url}）。",
                error_type=type(exc).__name__,
            ) from exc

        if response.status_code != 200:
            self._raise_for_generation_error(response)

        try:
            body = response.json()
        except ValueError as exc:
            raise TemporaryFailure(
                "云端 Qwen-TTS 返回了无法解析的 JSON 响应。",
                error_type="InvalidJsonResponse",
                status_code=response.status_code,
            ) from exc

        audio_url = self._extract_audio_url(body)
        if audio_url is None:
            raise TemporaryFailure(
                "云端 Qwen-TTS 响应中缺少音频下载地址。",
                error_type="MissingAudioUrl",
                status_code=response.status_code,
            )
        return audio_url

    async def _download_audio(self, audio_url: str) -> SynthesizedAudio:
        """从百炼返回的临时 OSS 链接下载完整音频字节。"""
        try:
            response = await self._client.get(audio_url)
        except httpx.TimeoutException as exc:
            raise TemporaryFailure(
                f"下载云端 Qwen-TTS 音频超时（{self._timeout_seconds:g}s）。",
                error_type="TimeoutError",
            ) from exc
        except httpx.RequestError as exc:
            raise TemporaryFailure(
                "下载云端 Qwen-TTS 音频文件失败。",
                error_type=type(exc).__name__,
            ) from exc

        if response.status_code != 200:
            raise TemporaryFailure(
                f"下载云端 Qwen-TTS 音频失败（HTTP {response.status_code}）。",
                error_type="AudioDownloadError",
                status_code=response.status_code,
            )

        audio_bytes = self._require_non_empty_audio(response)
        media_type, file_extension = self._resolve_audio_format(
            response.headers.get("content-type", ""),
            audio_url,
        )
        return SynthesizedAudio(
            audio_bytes=audio_bytes,
            media_type=media_type,
            file_extension=file_extension,
        )

    @staticmethod
    def _extract_audio_url(body: object) -> str | None:
        """从百炼响应体中提取 `output.audio.url`（兼容 `output.audio_url`）。"""
        if not isinstance(body, dict):
            return None
        output = body.get("output")
        if not isinstance(output, dict):
            return None
        audio = output.get("audio")
        if isinstance(audio, dict):
            url = audio.get("url")
            if isinstance(url, str) and url.strip():
                return url.strip()
        fallback_url = output.get("audio_url")
        if isinstance(fallback_url, str) and fallback_url.strip():
            return fallback_url.strip()
        return None

    @staticmethod
    def _resolve_audio_format(content_type_header: str, audio_url: str) -> tuple[str, str]:
        """按响应 `Content-Type` 或 OSS 文件后缀推断音频 MIME 与扩展名。"""
        normalized_type = content_type_header.split(";")[0].strip().lower()
        if normalized_type in _MEDIA_TYPE_TO_EXT:
            ext = _MEDIA_TYPE_TO_EXT[normalized_type]
            return _EXT_TO_MEDIA_TYPE[ext], ext

        path = urlparse(audio_url).path.lower()
        for ext, media_type in _EXT_TO_MEDIA_TYPE.items():
            if path.endswith(f".{ext}"):
                return media_type, ext
        return "audio/wav", "wav"

    @staticmethod
    def _raise_for_generation_error(response: httpx.Response) -> None:
        """按 HTTP 状态码区分鉴权失败、可重试故障与业务参数错误。"""
        detail = QwenCloudSynthesizer._extract_error_detail(response)
        if response.status_code in (401, 403):
            raise ServiceUnavailable(
                f"云端 Qwen-TTS 鉴权失败（HTTP {response.status_code}）：{detail}"
            )
        if response.status_code == 429 or response.status_code >= 500:
            raise TemporaryFailure(
                f"云端 Qwen-TTS 暂时不可用（HTTP {response.status_code}）：{detail}",
                error_type="RateLimitError" if response.status_code == 429 else "ServerError",
                status_code=response.status_code,
            )
        raise InvalidInputError(
            f"云端 Qwen-TTS 拒绝请求（HTTP {response.status_code}）：{detail}"
        )

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str:
        """从百炼错误 JSON 响应中提取错误码与简要说明。"""
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            code = body.get("code")
            message = body.get("message")
            if code and message:
                return f"{code}: {message}"
            if message:
                return str(message)
        return response.text.strip()[:200] or f"HTTP {response.status_code}"
