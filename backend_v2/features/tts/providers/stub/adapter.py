"""返回合法静音 WAV 的语音合成占位适配器。

用于自动化测试及未部署本地 GPU 时的开发联调。生成的音频为标准 16-bit 单声道
PCM WAV 文件，可被浏览器与音频播放器正常解码。
"""

from __future__ import annotations

import io
import wave

from contracts.tts import StubVoiceConfig, TtsProvider
from shared.errors import InvalidInputError

from ...domain.synthesis import SynthesisRequest, SynthesizedAudio
from ...synthesizer import TtsSynthesizer

# 默认生成 0.1 秒、22050 Hz 单声道 16-bit 静音 WAV，体积小且浏览器可直接播放。
_SAMPLE_RATE = 22050
_DURATION_SECONDS = 0.1


def _build_silent_wav_bytes(duration_seconds: float = _DURATION_SECONDS) -> bytes:
    """构造指定时长的合法 16-bit PCM 静音 WAV 字节流。"""
    frame_count = max(1, int(_SAMPLE_RATE * duration_seconds))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(_SAMPLE_RATE)
        wav_file.writeframes(b"\x00\x00" * frame_count)
    return buffer.getvalue()


class StubTtsSynthesizer(TtsSynthesizer):
    """内置静音占位语音合成引擎。"""

    def __init__(self, *, silent_wav_bytes: bytes | None = None) -> None:
        """初始化占位合成器，可选自定义返回字节。"""
        self._silent_wav_bytes = silent_wav_bytes or _build_silent_wav_bytes()

    @property
    def provider(self) -> TtsProvider:
        """返回占位引擎枚举。"""
        return TtsProvider.STUB

    @property
    def display_name(self) -> str:
        """返回面向界面展示的引擎名称。"""
        return "静音测试引擎（Stub）"

    @property
    def is_local(self) -> bool:
        """进程内占位引擎归为本地模式。"""
        return True

    async def synthesize(self, request: SynthesisRequest) -> SynthesizedAudio:
        """校验配置类型后立即返回合法静音 WAV。

        Args:
            request: 统一合成请求，其 `provider_config` 必须为 `StubVoiceConfig`。

        Returns:
            静音 WAV 原始音频对象。
        """
        if not isinstance(request.provider_config, StubVoiceConfig):
            raise InvalidInputError("StubTtsSynthesizer 仅接受 StubVoiceConfig。")
        return SynthesizedAudio(
            audio_bytes=self._silent_wav_bytes,
            media_type="audio/wav",
            file_extension="wav",
        )

    async def health_check(self) -> bool:
        """占位引擎始终可用。"""
        return True
