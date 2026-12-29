"""定义语音合成引擎的统一内部合成请求与原始音频结果。

`SynthesisRequest` 与 `SynthesizedAudio` 构成 `SpeechService` 与各 `TtsSynthesizer`
适配器之间的标准边界。
"""

from __future__ import annotations

from dataclasses import dataclass

from contracts.tts import (
    TtsProvider,
    VoiceProviderConfig,
    validate_provider_config_match,
)


def _require_non_empty(value: str, label: str) -> str:
    """校验必填字符串非空并返回去首尾空白后的值。"""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label}不能为空。")
    return cleaned


@dataclass(frozen=True, slots=True)
class SynthesisRequest:
    """送入具体 `TtsSynthesizer` 适配器的统一合成请求。

    Attributes:
        speech_text: 经口语清洗后的非空待朗读文本。
        provider: 目标语音引擎。
        provider_config: 对应引擎的强类型专属参数。
        speed: 语速倍率，范围 [0.5, 2.0]。
        emotion: 可选的角色回复表情名称（用于匹配情绪参考音频）。
    """

    speech_text: str
    provider: TtsProvider
    provider_config: VoiceProviderConfig
    speed: float = 1.0
    emotion: str | None = None

    def __post_init__(self) -> None:
        """校验待朗读文本、语速、表情及引擎配置一致性。"""
        object.__setattr__(self, "speech_text", _require_non_empty(self.speech_text, "待朗读文本"))
        if not 0.5 <= self.speed <= 2.0:
            raise ValueError("语速 speed 必须在 0.5 到 2.0 之间。")
        validate_provider_config_match(self.provider, self.provider_config)
        normalized_emotion = self.emotion.strip().lower() if isinstance(self.emotion, str) else None
        object.__setattr__(self, "emotion", normalized_emotion or None)


@dataclass(frozen=True, slots=True)
class SynthesizedAudio:
    """单个语音引擎返回的原始音频字节与封装格式。

    Attributes:
        audio_bytes: 合成得到的音频二进制内容。
        media_type: 对应的 HTTP MIME 类型（如 `audio/wav`）。
        file_extension: 落盘使用的不含点号扩展名（如 `wav`、`ogg`、`aac`）。
    """

    audio_bytes: bytes
    media_type: str
    file_extension: str

    def __post_init__(self) -> None:
        """校验音频内容非空并规范化 MIME 与扩展名。"""
        if not self.audio_bytes:
            raise ValueError("合成音频内容不能为空。")
        object.__setattr__(self, "media_type", _require_non_empty(self.media_type, "音频 MIME 类型"))
        cleaned_ext = _require_non_empty(self.file_extension, "音频扩展名").lstrip(".").lower()
        if not cleaned_ext:
            raise ValueError("音频扩展名不能为空。")
        object.__setattr__(self, "file_extension", cleaned_ext)

    @property
    def byte_size(self) -> int:
        """音频二进制内容的字节大小。"""
        return len(self.audio_bytes)
