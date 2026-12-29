"""映射语音合成（TTS）模块的角色音色档案与音频缓存索引表。

行对象只在 `features/tts/store/` 事务脚本中使用，由行类自身承担与领域对象
之间的转换与字段更新，避免各个事务脚本重复铺开大段字段赋值。
表结构变更由 `script/module_db_schema.py` 负责。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, Float, Index, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from contracts.tts import (
    CharacterVoiceProfile,
    SaveVoiceProfileCommand,
    TtsProvider,
    parse_provider_config,
)
from infrastructure.sqlite.base import Base
from infrastructure.sqlite.types import JSONText, UTCDateTime

from ..domain.audio_cache import AudioCacheRecord


class VoiceProfileRow(Base):
    """单个角色绑定的语音引擎与音色参数行。"""

    __tablename__ = "tts_voice_profiles"
    __table_args__ = (
        CheckConstraint("enabled IN (0, 1)"),
    )

    character_id: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    speed: Mapped[float] = mapped_column(Float, nullable=False, server_default="1.0")
    provider_config_json: Mapped[dict[str, Any]] = mapped_column(JSONText(), nullable=False)
    config_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

    @classmethod
    def from_command(
        cls,
        character_id: str,
        command: SaveVoiceProfileCommand,
        now: datetime,
    ) -> VoiceProfileRow:
        """从保存命令构造一条待入库的音色档案行。"""
        return cls(
            character_id=character_id,
            provider=command.provider.value,
            enabled=int(command.enabled),
            speed=command.speed,
            provider_config_json=command.provider_config.to_dict(),
            config_fingerprint=command.config_fingerprint(),
            created_at=now,
            updated_at=now,
        )

    def apply_command(self, command: SaveVoiceProfileCommand, now: datetime) -> None:
        """将更新命令写入已有档案行，保留原创建时间。"""
        self.provider = command.provider.value
        self.enabled = int(command.enabled)
        self.speed = command.speed
        self.provider_config_json = command.provider_config.to_dict()
        self.config_fingerprint = command.config_fingerprint()
        self.updated_at = now

    def to_domain(self) -> CharacterVoiceProfile:
        """将数据库行还原为公开契约 `CharacterVoiceProfile`。"""
        provider = TtsProvider(self.provider)
        return CharacterVoiceProfile(
            character_id=self.character_id,
            provider=provider,
            enabled=bool(self.enabled),
            speed=float(self.speed),
            provider_config=parse_provider_config(provider, self.provider_config_json),
            config_fingerprint=self.config_fingerprint,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class AudioCacheRow(Base):
    """已落盘合成音频的数据库缓存索引行。"""

    __tablename__ = "tts_audio_cache"
    __table_args__ = (
        Index("ix_tts_audio_cache_message", "message_id"),
        Index("ix_tts_audio_cache_character", "character_id", "last_accessed_at"),
    )

    cache_key: Mapped[str] = mapped_column(Text, primary_key=True)
    message_id: Mapped[str] = mapped_column(Text, nullable=False)
    character_id: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    speech_text: Mapped[str] = mapped_column(Text, nullable=False)
    emotion: Mapped[str | None] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(Text, nullable=False)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    last_accessed_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

    @classmethod
    def from_domain(cls, record: AudioCacheRecord) -> AudioCacheRow:
        """从缓存领域对象构造一条待入库的索引行。"""
        return cls(
            cache_key=record.cache_key,
            message_id=record.message_id,
            character_id=record.character_id,
            provider=record.provider.value,
            speech_text=record.speech_text,
            emotion=record.emotion,
            media_type=record.media_type,
            relative_path=record.relative_path,
            byte_size=record.byte_size,
            created_at=record.created_at,
            last_accessed_at=record.last_accessed_at,
        )

    def apply_domain(self, record: AudioCacheRecord) -> None:
        """用新的缓存记录原地覆盖已有索引行，保留原创建时间。"""
        self.message_id = record.message_id
        self.character_id = record.character_id
        self.provider = record.provider.value
        self.speech_text = record.speech_text
        self.emotion = record.emotion
        self.media_type = record.media_type
        self.relative_path = record.relative_path
        self.byte_size = record.byte_size
        self.last_accessed_at = record.last_accessed_at

    def to_domain(self) -> AudioCacheRecord:
        """将数据库行还原为不可变领域对象 `AudioCacheRecord`。"""
        return AudioCacheRecord(
            cache_key=self.cache_key,
            message_id=self.message_id,
            character_id=self.character_id,
            provider=TtsProvider(self.provider),
            speech_text=self.speech_text,
            emotion=self.emotion,
            media_type=self.media_type,
            relative_path=self.relative_path,
            byte_size=int(self.byte_size),
            created_at=self.created_at,
            last_accessed_at=self.last_accessed_at,
        )
