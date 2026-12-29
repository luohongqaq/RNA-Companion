"""定义音频缓存索引记录及缓存键计算规则。

`AudioCacheRecord` 对应 SQLite `tts_audio_cache` 表的一行目录记录，指向落盘在
`AudioStorage` 中的实际音频文件；缓存键由 `AudioCacheRecord.build_cache_key()`
统一计算，确保修改音色、表情或朗读文本后自动失效旧缓存。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from contracts.tts import SpeechAudioResult, TtsProvider


def _require_non_empty(value: str, label: str) -> str:
    """校验必填字符串非空并返回去首尾空白后的值。"""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label}不能为空。")
    return cleaned


@dataclass(frozen=True, slots=True)
class AudioCacheRecord:
    """已落盘音频文件对应的数据库缓存索引记录。

    Attributes:
        cache_key: 确定性 SHA-256 缓存键。
        message_id: 关联的消息标识。
        character_id: 关联的角色标识。
        provider: 生成该缓存音频的语音引擎。
        speech_text: 实际送入引擎的口语清洗文本。
        emotion: 合成时使用的规范化表情名称，可为 None。
        media_type: 音频 HTTP MIME 类型。
        relative_path: 相对音频缓存根目录的落盘路径。
        byte_size: 音频文件字节大小。
        created_at: 首次写入缓存的 UTC 时间。
        last_accessed_at: 最近一次命中读取的 UTC 时间。
    """

    cache_key: str
    message_id: str
    character_id: str
    provider: TtsProvider
    speech_text: str
    emotion: str | None
    media_type: str
    relative_path: str
    byte_size: int
    created_at: datetime
    last_accessed_at: datetime

    def __post_init__(self) -> None:
        """校验缓存索引关键字段非空且字节大小为正。"""
        object.__setattr__(self, "cache_key", _require_non_empty(self.cache_key, "缓存键"))
        object.__setattr__(self, "message_id", _require_non_empty(self.message_id, "消息标识"))
        object.__setattr__(self, "character_id", _require_non_empty(self.character_id, "角色标识"))
        object.__setattr__(self, "speech_text", _require_non_empty(self.speech_text, "朗读文本"))
        object.__setattr__(self, "media_type", _require_non_empty(self.media_type, "音频 MIME 类型"))
        object.__setattr__(self, "relative_path", _require_non_empty(self.relative_path, "缓存相对路径"))
        normalized_emotion = self.emotion.strip().lower() if isinstance(self.emotion, str) else None
        object.__setattr__(self, "emotion", normalized_emotion or None)
        if self.byte_size <= 0:
            raise ValueError("音频缓存字节大小必须大于 0。")

    def to_audio_result(
        self,
        audio_bytes: bytes,
        *,
        cache_hit: bool = True,
    ) -> SpeechAudioResult:
        """将已读取的音频字节与当前缓存索引组装为公开结果对象。"""
        return SpeechAudioResult.ready(
            audio_bytes=audio_bytes,
            media_type=self.media_type,
            provider=self.provider,
            speech_text=self.speech_text,
            cache_hit=cache_hit,
        )

    @staticmethod
    def build_cache_key(
        *,
        message_id: str,
        speech_text: str,
        emotion: str | None,
        config_fingerprint: str,
    ) -> str:
        """为单条消息的特定音色与情绪计算确定性音频缓存键。

        在查询缓存前尚未构造记录实例，因此作为静态方法归属在缓存记录类上。
        当角色更换音色权重、参考音频、语速或切换引擎时，`config_fingerprint`
        会随之变化，从而自动触发新语音合成而不会误播旧缓存。

        Args:
            message_id: 消息唯一标识。
            speech_text: 清洗后的口语文本。
            emotion: 可选表情名称（大小写不敏感）。
            config_fingerprint: 角色音色档案的配置指纹。

        Returns:
            64 位十六进制 SHA-256 缓存键。
        """
        cleaned_message_id = _require_non_empty(message_id, "消息标识")
        cleaned_speech_text = _require_non_empty(speech_text, "待朗读文本")
        cleaned_fingerprint = _require_non_empty(config_fingerprint, "音色配置指纹")
        normalized_emotion = emotion.strip().lower() if isinstance(emotion, str) else None

        canonical = json.dumps(
            {
                "message_id": cleaned_message_id,
                "speech_text": cleaned_speech_text,
                "emotion": normalized_emotion or "",
                "config_fingerprint": cleaned_fingerprint,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return sha256(canonical.encode("utf-8")).hexdigest()
