"""定义语音合成（TTS）HTTP 接口的请求与响应模型。

路由层通过本模块校验客户端入参，并将 `contracts.tts` 公开契约投影为稳定的
HTTP JSON 响应，避免将内部字段直接暴露给外部调用方。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from contracts.tts import (
    CharacterVoiceProfile,
    SaveVoiceProfileCommand,
    TtsProvider,
    TtsProviderInfo,
    parse_provider_config,
)
from shared.errors import InvalidInputError


class TtsProviderResponse(BaseModel):
    """单个语音引擎的可用状态响应。"""

    provider: TtsProvider
    display_name: str
    is_local: bool
    available: bool
    detail: str = ""

    @classmethod
    def from_info(cls, info: TtsProviderInfo) -> TtsProviderResponse:
        """从引擎公开状态契约构造响应模型。"""
        return cls(
            provider=info.provider,
            display_name=info.display_name,
            is_local=info.is_local,
            available=info.available,
            detail=info.detail,
        )


class TtsProvidersResponse(BaseModel):
    """已注册语音引擎列表响应。"""

    items: list[TtsProviderResponse]


class VoiceProfileUpsertRequest(BaseModel):
    """保存或更新角色音色档案的请求体。"""

    provider: TtsProvider
    enabled: bool = True
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    provider_config: dict[str, Any] = Field(default_factory=dict)

    def to_command(self) -> SaveVoiceProfileCommand:
        """校验引擎专属参数并转换为业务保存命令。

        Raises:
            InvalidInputError: 引擎专属参数缺失或取值非法。
        """
        try:
            typed_config = parse_provider_config(self.provider, self.provider_config)
            return SaveVoiceProfileCommand(
                provider=self.provider,
                provider_config=typed_config,
                enabled=self.enabled,
                speed=self.speed,
            )
        except (TypeError, ValueError) as exc:
            raise InvalidInputError(str(exc)) from exc


class VoiceProfileResponse(BaseModel):
    """角色音色档案响应。"""

    character_id: str
    provider: TtsProvider
    enabled: bool
    speed: float
    provider_config: dict[str, Any]
    config_fingerprint: str
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_profile(cls, profile: CharacterVoiceProfile) -> VoiceProfileResponse:
        """从角色音色公开契约构造响应模型。"""
        return cls(
            character_id=profile.character_id,
            provider=profile.provider,
            enabled=profile.enabled,
            speed=profile.speed,
            provider_config=profile.provider_config.to_dict(),
            config_fingerprint=profile.config_fingerprint,
            created_at=profile.created_at,
            updated_at=profile.updated_at,
        )


class TtsPreviewRequest(BaseModel):
    """设置页试听语音的请求体。"""

    character_id: str = Field(..., min_length=1)
    text: str = Field(..., min_length=1)
    emotion: str | None = None
    speed: float | None = Field(default=None, ge=0.5, le=2.0)
