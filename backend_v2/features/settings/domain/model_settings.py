"""管理模型用途及连接引用。

用户设置通过这里解析连接，再由各业务设置生成对应的模型参数。
"""

from dataclasses import dataclass, fields

from contracts.settings import ModelConnectionSettings, UserSettingsSnapshot
from shared.errors import InvalidInputError


@dataclass(frozen=True, kw_only=True)
class ModelSettings:
    """保存各用途显式分配的连接，留空的用途沿用运行时回退规则。"""

    reply: ModelConnectionSettings | None = None
    chat_only: ModelConnectionSettings | None = None
    compaction: ModelConnectionSettings | None = None
    generation: ModelConnectionSettings | None = None
    daily: ModelConnectionSettings | None = None
    review: ModelConnectionSettings | None = None
    search: ModelConnectionSettings | None = None
    summary: ModelConnectionSettings | None = None

    @classmethod
    def from_preferences(cls, preferences: UserSettingsSnapshot) -> "ModelSettings":
        """按用途解析厂商与模型绑定，拼成运行时可复用的连接对象。"""
        roles = {item.name for item in fields(cls)}
        resolved = {}
        for role, binding in preferences.assignments.items():
            if role not in roles:
                raise InvalidInputError("不支持的模型用途")
            provider = preferences.providers.get(binding.provider_id)
            if provider is None:
                raise InvalidInputError("所选厂商不存在，请重新选择")
            if not provider.api_key:
                raise InvalidInputError(f"请先配置「{provider.name}」的密钥")
            resolved[role] = ModelConnectionSettings(
                name=provider.name,
                base_url=provider.base_url,
                model=binding.model,
                api_key=provider.api_key,
            )
        return cls(**resolved)
