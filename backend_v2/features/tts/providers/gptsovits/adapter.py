"""对接本地 GPT-SoVITS (`api_v2.py`) HTTP 服务的语音合成适配器。

`api_v2.py` 的权重切换接口（`/set_gpt_weights`、`/set_sovits_weights`）属于
进程级全局状态。本适配器继承 `HttpTtsSynthesizer`，通过 `asyncio.Lock` 串行化
权重切换与整段合成过程并缓存已加载权重路径，保证同角色连续合成零切换开销、
跨角色并发请求不互相顶掉权重。
"""

from __future__ import annotations

import asyncio
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from contracts.tts import GptSovitsVoiceConfig, TtsProvider
from shared.errors import InvalidInputError, TemporaryFailure

from ...domain.synthesis import SynthesisRequest, SynthesizedAudio
from ...synthesizer import PcmListener
from ..base import LOCAL_HEALTH_CHECK_TIMEOUT_SECONDS, HttpTtsSynthesizer


class GptSovitsSynthesizer(HttpTtsSynthesizer):
    """本地 GPT-SoVITS (`api_v2.py`) 适配器。

    Args:
        base_url: 本地 `api_v2.py` 基地址（如 `http://127.0.0.1:9880`）。
        timeout_seconds: 单次合成或切换权重的 HTTP 超时上限（秒）。
        http_client: 可选外部注入的 `httpx.AsyncClient`（由运行时管理或供测试替换）。
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """初始化 GPT-SoVITS HTTP 客户端与进程级权重切换锁。"""
        super().__init__(
            base_url,
            service_label="本地 GPT-SoVITS",
            timeout_seconds=timeout_seconds,
            http_client=http_client,
            bind_base_url=True,
        )
        # 保护进程级全局权重状态：切换权重与随后的一次 /tts 合成必须在同一把锁内完成。
        self._lock = asyncio.Lock()
        self._loaded_gpt_weights: str | None = None
        self._loaded_sovits_weights: str | None = None

    @property
    def provider(self) -> TtsProvider:
        """返回 GPT-SoVITS 引擎标识。"""
        return TtsProvider.GPT_SOVITS

    @property
    def display_name(self) -> str:
        """返回面向界面展示的引擎名称。"""
        return "GPT-SoVITS（本地）"

    @property
    def is_local(self) -> bool:
        """本地部署引擎返回 True。"""
        return True

    def reset_loaded_weights(self) -> None:
        """清空本地记录的已加载权重缓存，下次合成前强制重新对齐。"""
        self._loaded_gpt_weights = None
        self._loaded_sovits_weights = None

    async def synthesize(self, request: SynthesisRequest) -> SynthesizedAudio:
        """仅取完整音频，仍按相同协议读取并修复流式 WAV。"""
        return await self.synthesize_stream(request, None)

    async def synthesize_stream(
        self, request: SynthesisRequest, on_pcm: PcmListener | None,
    ) -> SynthesizedAudio:
        """按需切换权重并调用 `POST /tts` 完成整段语音合成。

        Args:
            request: 统一语音合成请求，其 `provider_config` 必须为 `GptSovitsVoiceConfig`。
            on_pcm: 接收采样率和音频片段的可选回调。

        Returns:
            包含音频字节、MIME 类型与文件扩展名的原始音频结果。

        Raises:
            InvalidInputError: 权重路径无效、参考音频缺失或请求参数被引擎拒绝（HTTP 4xx）。
            TemporaryFailure: 本地服务未启动、超时、连接中断或返回 5xx / 空音频。
        """
        if not isinstance(request.provider_config, GptSovitsVoiceConfig):
            raise InvalidInputError("GptSovitsSynthesizer 仅接受 GptSovitsVoiceConfig。")

        config = request.provider_config
        payload = config.build_tts_payload(
            text=request.speech_text,
            speed_factor=request.speed,
            emotion=request.emotion,
        )

        async with self._lock:
            # 1. 按需同步 GPT 与 SoVITS 权重，避免同一角色重复切换浪费耗时。
            await self._ensure_weights_loaded(config)

            # 持锁到最后一个片段，防止中途切换角色权重。
            if config.audio_format == "wav":
                with self._map_network_errors():
                    async with self._client.stream("POST", "/tts", json=payload) as response:
                        if response.status_code != 200:
                            await response.aread()
                            self._raise_for_http_error(response, action="语音合成")
                        return await self._read_wav(response, on_pcm)

            response = await self._request("POST", "/tts", json=payload)
            if response.status_code != 200:
                self._raise_for_http_error(response, action="语音合成")

            audio_bytes = self._require_non_empty_audio(response)
            media_type = self._extract_media_type(response, fallback=f"audio/{config.audio_format}")
            return SynthesizedAudio(
                audio_bytes=audio_bytes,
                media_type=media_type,
                file_extension=config.audio_format,
            )

    @staticmethod
    async def _read_wav(response: httpx.Response, on_pcm: PcmListener | None) -> SynthesizedAudio:
        """解析 api_v2 的固定 WAV 头，逐块转发 PCM，结束后回填文件长度供缓存。"""
        audio = bytearray()
        sample_rate = 0
        sent = 44
        async for chunk in response.aiter_bytes():
            audio.extend(chunk)
            if len(audio) < 44:
                continue
            if not sample_rate:
                # api_v2 先发空 WAV 头，后发裸 PCM。HTTP 分块可能切开头部或采样点。
                sample_rate = struct.unpack_from("<I", audio, 24)[0]
                if (
                    audio[:4] != b"RIFF" or audio[8:16] != b"WAVEfmt "
                    or struct.unpack_from("<IHH", audio, 16) != (16, 1, 1)
                    or audio[32:40] != b"\x02\x00\x10\x00data" or not sample_rate
                ):
                    raise TemporaryFailure("GPT-SoVITS 流式音频应为单声道 PCM16 WAV。")
            end = len(audio) - len(audio) % 2
            if on_pcm and end > sent:
                on_pcm(sample_rate, bytes(audio[sent:end]))
                sent = end

        if len(audio) <= 44:
            raise TemporaryFailure("GPT-SoVITS 返回空音频。")
        size = len(audio) - 44
        if size % 2 or struct.unpack_from("<I", audio, 40)[0] not in (0, size):
            raise TemporaryFailure("GPT-SoVITS 音频不完整。")
        struct.pack_into("<I", audio, 4, size + 36)
        struct.pack_into("<I", audio, 40, size)
        return SynthesizedAudio(audio_bytes=bytes(audio), media_type="audio/wav", file_extension="wav")

    async def health_check(self) -> bool:
        """通过 FastAPI 内置 `/openapi.json` 探测本地 GPT-SoVITS 服务是否在线。"""
        try:
            response = await self._client.get(
                "/openapi.json",
                timeout=httpx.Timeout(LOCAL_HEALTH_CHECK_TIMEOUT_SECONDS),
            )
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def _ensure_weights_loaded(self, config: GptSovitsVoiceConfig) -> None:
        """在锁内比对并切换发生变化的 GPT / SoVITS 权重文件。"""
        if config.gpt_weights_path and config.gpt_weights_path != self._loaded_gpt_weights:
            response = await self._request(
                "GET",
                "/set_gpt_weights",
                params={"weights_path": config.gpt_weights_path},
            )
            if response.status_code != 200:
                self._raise_for_http_error(response, action="切换 GPT 权重")
            self._loaded_gpt_weights = config.gpt_weights_path

        if config.sovits_weights_path and config.sovits_weights_path != self._loaded_sovits_weights:
            response = await self._request(
                "GET",
                "/set_sovits_weights",
                params={"weights_path": config.sovits_weights_path},
            )
            if response.status_code != 200:
                self._raise_for_http_error(response, action="切换 SoVITS 权重")
            self._loaded_sovits_weights = config.sovits_weights_path

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """统一执行 HTTP 请求并将网络故障映射为 TemporaryFailure。"""
        with self._map_network_errors():
            return await self._client.request(method, path, **kwargs)

    @contextmanager
    def _map_network_errors(self) -> Iterator[None]:
        """将连接和流读取阶段的网络故障统一转换为临时失败。"""
        try:
            yield
        except httpx.TimeoutException as exc:
            # 超时或断连可能伴随本地进程重启，清空权重缓存以便恢复后重新加载。
            self.reset_loaded_weights()
            raise TemporaryFailure(
                f"本地 GPT-SoVITS 请求超时（{self._timeout_seconds:g}s）。",
                error_type="TimeoutError",
            ) from exc
        except httpx.RequestError as exc:
            self.reset_loaded_weights()
            raise TemporaryFailure(
                f"无法连接本地 GPT-SoVITS 服务（{self._base_url}）。",
                error_type=type(exc).__name__,
            ) from exc

    @staticmethod
    def _raise_for_http_error(response: httpx.Response, *, action: str) -> None:
        """按状态码区分客户端配置错误（4xx）与服务端暂时故障（5xx）。"""
        detail = GptSovitsSynthesizer._extract_error_detail(response)
        if response.status_code >= 500:
            raise TemporaryFailure(
                f"本地 GPT-SoVITS {action}失败（HTTP {response.status_code}）：{detail}",
                error_type="ServerError",
                status_code=response.status_code,
            )
        raise InvalidInputError(f"本地 GPT-SoVITS {action}被拒绝（HTTP {response.status_code}）：{detail}")

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str:
        """从 api_v2.py 的 JSON 或纯文本响应中提取简短错误原因。"""
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            parts = [str(body[key]).strip() for key in ("message", "Exception", "detail") if body.get(key)]
            if parts:
                return " / ".join(parts)
        text = response.text.strip()
        return text[:200] if text else "未知错误"
