"""对接本地 Style-Bert-VITS2 (`server_fastapi.py`) HTTP 服务的语音合成适配器。

本地 SBV2 服务端按 `model_name` 管理多模型与风格向量，无需全局权重切换接口。
本适配器继承 `HttpTtsSynthesizer`，负责将统一 `SynthesisRequest` 转换为
`POST /voice` 查询参数、执行探活与错误分类，并将返回的 WAV 音频流封装为
`SynthesizedAudio`。
"""

from __future__ import annotations

import httpx

from contracts.tts import StyleBertVits2VoiceConfig, TtsProvider
from shared.errors import InvalidInputError, TemporaryFailure

from ...domain.synthesis import SynthesisRequest, SynthesizedAudio
from ..base import LOCAL_HEALTH_CHECK_TIMEOUT_SECONDS, HttpTtsSynthesizer


class StyleBertVits2Synthesizer(HttpTtsSynthesizer):
    """本地 Style-Bert-VITS2 (`server_fastapi.py`) 适配器。

    Args:
        base_url: 本地 SBV2 HTTP 基地址（默认 `http://127.0.0.1:5000`）。
        timeout_seconds: 单次合成请求的超时上限（秒）。
        http_client: 可选外部注入的 `httpx.AsyncClient`（供运行时管理或测试替换）。
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """初始化 Style-Bert-VITS2 HTTP 客户端。"""
        super().__init__(
            base_url,
            service_label="本地 Style-Bert-VITS2",
            timeout_seconds=timeout_seconds,
            http_client=http_client,
            bind_base_url=True,
        )

    @property
    def provider(self) -> TtsProvider:
        """返回 Style-Bert-VITS2 引擎标识。"""
        return TtsProvider.STYLE_BERT_VITS2

    @property
    def display_name(self) -> str:
        """返回面向界面展示的引擎名称。"""
        return "Style-Bert-VITS2（本地）"

    @property
    def is_local(self) -> bool:
        """本地部署引擎返回 True。"""
        return True

    async def synthesize(self, request: SynthesisRequest) -> SynthesizedAudio:
        """调用本地 SBV2 `POST /voice` 完成整段语音合成。

        Args:
            request: 统一语音合成请求，其 `provider_config` 必须为 `StyleBertVits2VoiceConfig`。

        Returns:
            包含 WAV 音频字节、MIME 类型与扩展名的原始音频对象。

        Raises:
            InvalidInputError: 模型名、说话人、风格名或参数非法（HTTP 4xx）。
            TemporaryFailure: 本地服务未启动、超时、断连、5xx 或返回空音频。
        """
        if not isinstance(request.provider_config, StyleBertVits2VoiceConfig):
            raise InvalidInputError("StyleBertVits2Synthesizer 仅接受 StyleBertVits2VoiceConfig。")

        params = request.provider_config.build_voice_params(
            text=request.speech_text,
            speed=request.speed,
            emotion=request.emotion,
        )
        try:
            response = await self._client.post("/voice", params=params)
        except httpx.TimeoutException as exc:
            raise TemporaryFailure(
                f"本地 Style-Bert-VITS2 请求超时（{self._timeout_seconds:g}s）。",
                error_type="TimeoutError",
            ) from exc
        except httpx.RequestError as exc:
            raise TemporaryFailure(
                f"无法连接本地 Style-Bert-VITS2 服务（{self._base_url}）。",
                error_type=type(exc).__name__,
            ) from exc

        if response.status_code != 200:
            self._raise_for_http_error(response)

        audio_bytes = self._require_non_empty_audio(response)
        media_type = self._extract_media_type(response, fallback="audio/wav")
        return SynthesizedAudio(
            audio_bytes=audio_bytes,
            media_type=media_type,
            file_extension="wav",
        )

    async def health_check(self) -> bool:
        """通过 `GET /models/info` 探测本地 SBV2 服务是否在线。"""
        try:
            response = await self._client.get(
                "/models/info",
                timeout=httpx.Timeout(LOCAL_HEALTH_CHECK_TIMEOUT_SECONDS),
            )
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    @staticmethod
    def _raise_for_http_error(response: httpx.Response) -> None:
        """按状态码区分参数校验错误（4xx）与服务端暂时故障（5xx）。"""
        detail = StyleBertVits2Synthesizer._extract_error_detail(response)
        if response.status_code >= 500:
            raise TemporaryFailure(
                f"本地 Style-Bert-VITS2 合成失败（HTTP {response.status_code}）：{detail}",
                error_type="ServerError",
                status_code=response.status_code,
            )
        raise InvalidInputError(
            f"本地 Style-Bert-VITS2 拒绝请求（HTTP {response.status_code}）：{detail}"
        )

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str:
        """从 FastAPI 错误响应中提取简短原因。"""
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("detail"):
            detail = body["detail"]
            if isinstance(detail, list) and detail and isinstance(detail[0], dict):
                return str(detail[0].get("msg") or detail)
            return str(detail)
        text = response.text.strip()
        return text[:200] if text else "未知错误"
