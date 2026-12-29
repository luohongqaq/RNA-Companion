"""整理记忆生产、日记和审核的独立模型覆盖值。

设置服务仅覆盖显式分配的用途，沿用记忆运行时已有的日记继承规则。
"""

from dataclasses import dataclass, field

from contracts.settings import UNSET, Unset, VectorConnectionSettings

from .model_settings import ModelSettings
from .parameter_settings import ParameterSettings


@dataclass(frozen=True, kw_only=True)
class MemorySettings(ParameterSettings):
    """保存生产、审核和在线重排的用户设置。"""

    event_generation_count: int | Unset = UNSET
    pool_size: int | Unset = UNSET
    generation_temperature: float | None | Unset = UNSET
    generation_max_output_tokens: int | Unset = UNSET
    generation_reasoning_effort: str | None | Unset = UNSET
    review_reasoning_effort: str | Unset = UNSET
    online_rerank_limit: int | Unset = UNSET
    vector: VectorConnectionSettings | None = field(default=None, repr=False)

    def to_overrides(self, models: ModelSettings) -> dict:
        """给显式分配的用途绑定模型与网关，日记缺省时继续继承生产模型。"""
        changes = self._parameters()
        if self.vector is not None:
            changes["embedding_url"] = self.vector.base_url
            changes["embedding_api_key"] = self.vector.api_key
        profiles = (
            ("generation", models.generation),
            ("daily", models.daily),
            ("review", models.review),
        )
        for role, profile in profiles:
            if profile is None:
                continue
            url_field = "review_url" if role == "review" else role + "_base_url"
            changes[url_field] = profile.base_url
            changes[role + "_api_key"] = profile.api_key
            changes[role + "_model"] = profile.model
        return changes
