"""定义语音合成结果与跳过原因的公开契约。

路由层据此返回音频二进制流，或在未配置音色、口语清洗后为空等正常业务分支下
返回无内容状态，不把正常跳过当作服务端故障。
"""

from dataclasses import dataclass
from enum import StrEnum

from .provider import TtsProvider


class SpeechSkipReason(StrEnum):
    """未生成音频时的正常业务原因。"""

    TTS_DISABLED = "tts_disabled"
    VOICE_NOT_CONFIGURED = "voice_not_configured"
    VOICE_DISABLED = "voice_disabled"
    EMPTY_SPEECH_TEXT = "empty_speech_text"


@dataclass(frozen=True, slots=True)
class SpeechAudioResult:
    """一次消息朗读或试听合成的结果。

    当 `audio_bytes` 非空时表示已就绪（直接命中缓存或本次新合成）；
    当 `skip_reason` 非空时表示按业务规则跳过合成，此时 `audio_bytes` 为空。

    Attributes:
        audio_bytes: 合成或缓存读取到的音频二进制内容；跳过时为空字节串。
        media_type: 音频 MIME 类型（如 `audio/wav`）；跳过时为空字符串。
        provider: 实际执行合成或生成该缓存的引擎；跳过时为 None。
        speech_text: 经口语清洗后实际送去合成的文本；跳过时为空字符串。
        cache_hit: 是否直接命中了落盘音频缓存。
        skip_reason: 正常跳过时的原因；已生成音频时为 None。
    """

    audio_bytes: bytes = b""
    media_type: str = ""
    provider: TtsProvider | None = None
    speech_text: str = ""
    cache_hit: bool = False
    skip_reason: SpeechSkipReason | None = None

    def __post_init__(self) -> None:
        """保证就绪结果与跳过结果二选一且字段自洽。"""
        if self.skip_reason is not None:
            if self.audio_bytes:
                raise ValueError("跳过的语音结果不能携带音频字节。")
            return
        if not self.audio_bytes:
            raise ValueError("就绪的语音结果必须包含非空音频字节。")
        if not self.media_type.strip():
            raise ValueError("就绪的语音结果必须声明 media_type。")
        if self.provider is None:
            raise ValueError("就绪的语音结果必须声明 provider。")

    @property
    def has_audio(self) -> bool:
        """是否存在可播放的音频内容。"""
        return self.skip_reason is None and bool(self.audio_bytes)

    @classmethod
    def skipped(cls, reason: SpeechSkipReason) -> "SpeechAudioResult":
        """构造按正常业务规则跳过语音合成的结果。"""
        return cls(skip_reason=reason)

    @classmethod
    def ready(
        cls,
        *,
        audio_bytes: bytes,
        media_type: str,
        provider: TtsProvider,
        speech_text: str,
        cache_hit: bool = False,
    ) -> "SpeechAudioResult":
        """构造包含可播放音频内容的就绪结果。"""
        return cls(
            audio_bytes=audio_bytes,
            media_type=media_type,
            provider=provider,
            speech_text=speech_text,
            cache_hit=cache_hit,
        )
