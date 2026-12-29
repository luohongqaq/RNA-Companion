"""定义角色音色档案与跨引擎分发工具的公开契约。

通用字段（所属角色、引擎标识、启停开关、默认语速）由 `CharacterVoiceProfile`
与 `SaveVoiceProfileCommand` 统一承载；各引擎专属参数拆放在 `contracts/tts/providers/`
下按引擎独立维护，本文件只负责聚合联合类型、按引擎分发解析与计算配置指纹。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any, Mapping

from .provider import TtsProvider
from .providers import (
    GptSovitsReferenceAudio,
    GptSovitsVoiceConfig,
    QwenCloudVoiceConfig,
    StubVoiceConfig,
    StyleBertVits2VoiceConfig,
)

VoiceProviderConfig = (
    GptSovitsVoiceConfig | StyleBertVits2VoiceConfig | QwenCloudVoiceConfig | StubVoiceConfig
)


def _require_non_empty(value: str, label: str) -> str:
    """校验必填字符串非空并返回去首尾空白后的值。"""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label}不能为空。")
    return cleaned


def parse_provider_config(
    provider: TtsProvider,
    payload: Mapping[str, Any],
) -> VoiceProviderConfig:
    """按引擎标识解析并校验对应的专属音色配置。

    Args:
        provider: 目标语音引擎。
        payload: 引擎专属配置字典。

    Returns:
        强类型的引擎专属配置对象。
    """
    if provider is TtsProvider.GPT_SOVITS:
        return GptSovitsVoiceConfig.from_dict(payload)
    if provider is TtsProvider.STYLE_BERT_VITS2:
        return StyleBertVits2VoiceConfig.from_dict(payload)
    if provider is TtsProvider.QWEN_CLOUD:
        return QwenCloudVoiceConfig.from_dict(payload)
    if provider is TtsProvider.STUB:
        return StubVoiceConfig.from_dict(payload)
    raise ValueError(f"未支持的语音合成引擎：{provider}")


def validate_provider_config_match(provider: TtsProvider, config: VoiceProviderConfig) -> None:
    """确保声明的 provider 与引擎专属配置类型一致。"""
    if provider is TtsProvider.GPT_SOVITS and not isinstance(config, GptSovitsVoiceConfig):
        raise ValueError("gpt_sovits 引擎必须提供 GptSovitsVoiceConfig。")
    if provider is TtsProvider.STYLE_BERT_VITS2 and not isinstance(config, StyleBertVits2VoiceConfig):
        raise ValueError("style_bert_vits2 引擎必须提供 StyleBertVits2VoiceConfig。")
    if provider is TtsProvider.QWEN_CLOUD and not isinstance(config, QwenCloudVoiceConfig):
        raise ValueError("qwen_cloud 引擎必须提供 QwenCloudVoiceConfig。")
    if provider is TtsProvider.STUB and not isinstance(config, StubVoiceConfig):
        raise ValueError("stub 引擎必须提供 StubVoiceConfig。")


def compute_voice_config_fingerprint(
    provider: TtsProvider,
    speed: float,
    provider_config: VoiceProviderConfig,
) -> str:
    """计算音色参数的确定性指纹，用于缓存键在音色变更后自动失效。

    不包含 `enabled` 开关与时间戳，确保仅在影响发声的参数改变时刷新缓存。

    Args:
        provider: 语音引擎枚举。
        speed: 默认语速倍率。
        provider_config: 引擎专属配置对象。

    Returns:
        十六进制 SHA-256 指纹。
    """
    canonical = json.dumps(
        {
            "provider": provider.value,
            "speed": round(speed, 4),
            "provider_config": provider_config.to_dict(),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class SaveVoiceProfileCommand:
    """保存或更新单个角色音色档案的命令。

    Attributes:
        provider: 选用的语音引擎。
        provider_config: 对应引擎的专属参数对象。
        enabled: 是否为该角色启用语音合成，默认 True。
        speed: 语速倍率，范围 [0.5, 2.0]，默认 1.0。
    """

    provider: TtsProvider
    provider_config: VoiceProviderConfig
    enabled: bool = True
    speed: float = 1.0

    def __post_init__(self) -> None:
        """校验语速范围以及引擎与专属配置类型是否匹配。"""
        if not 0.5 <= self.speed <= 2.0:
            raise ValueError("语速 speed 必须在 0.5 到 2.0 之间。")
        validate_provider_config_match(self.provider, self.provider_config)

    def config_fingerprint(self) -> str:
        """计算本次音色配置对应的缓存指纹。"""
        return compute_voice_config_fingerprint(self.provider, self.speed, self.provider_config)


@dataclass(frozen=True, slots=True)
class CharacterVoiceProfile:
    """已落库的角色音色档案公开视图。

    Attributes:
        character_id: 所属角色标识。
        provider: 绑定的语音引擎。
        enabled: 是否启用语音合成。
        speed: 默认语速倍率。
        provider_config: 强类型的引擎专属参数。
        config_fingerprint: 当前参数对应的确定性指纹。
        created_at: 创建 UTC 时间。
        updated_at: 最近更新 UTC 时间。
    """

    character_id: str
    provider: TtsProvider
    enabled: bool
    speed: float
    provider_config: VoiceProviderConfig
    config_fingerprint: str
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        """校验角色标识、语速、配置类型及指纹合法性。"""
        object.__setattr__(self, "character_id", _require_non_empty(self.character_id, "角色标识"))
        if not 0.5 <= self.speed <= 2.0:
            raise ValueError("语速 speed 必须在 0.5 到 2.0 之间。")
        validate_provider_config_match(self.provider, self.provider_config)
        object.__setattr__(self, "config_fingerprint", _require_non_empty(self.config_fingerprint, "配置指纹"))

    @property
    def speech_language(self) -> str:
        """归一化当前音色配置对应的语音朗读语种（`"ja"` 或 `"zh"`）。"""
        config = self.provider_config
        if isinstance(config, GptSovitsVoiceConfig):
            return "ja" if config.text_lang.strip().lower() in {"ja", "all_ja", "jp"} else "zh"
        if isinstance(config, StyleBertVits2VoiceConfig):
            return "ja" if config.language.strip().upper() == "JP" else "zh"
        if isinstance(config, QwenCloudVoiceConfig):
            return "ja" if config.language_type.strip().lower() in {"japanese", "ja", "jp"} else "zh"
        return "zh"

    @property
    def requires_japanese_speech(self) -> bool:
        """判断当前音色是否配置为日语配音模式。"""
        return self.speech_language == "ja"


__all__ = [
    "CharacterVoiceProfile",
    "GptSovitsReferenceAudio",
    "GptSovitsVoiceConfig",
    "QwenCloudVoiceConfig",
    "SaveVoiceProfileCommand",
    "StubVoiceConfig",
    "StyleBertVits2VoiceConfig",
    "VoiceProviderConfig",
    "compute_voice_config_fingerprint",
    "parse_provider_config",
    "validate_provider_config_match",
]
