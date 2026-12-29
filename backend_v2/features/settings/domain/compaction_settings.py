"""配置上下文窗口与压缩模型。

设置服务只允许调整窗口额度和压缩水位等参数，水位顺序由摘要模块统一检查。
"""

from dataclasses import dataclass

from contracts.settings import UNSET, ModelConnectionSettings, Unset

from .parameter_settings import ParameterSettings


@dataclass(frozen=True, kw_only=True)
class CompactionSettings(ParameterSettings):
    """保存上下文容量、压缩水位、保留回合和摘要比例。"""

    window_tokens: int | Unset = UNSET
    prepare_ratio: float | Unset = UNSET
    hard_ratio: float | Unset = UNSET
    retain_turns: int | Unset = UNSET
    summary_ratio: float | Unset = UNSET

    def to_overrides(self, profile: ModelConnectionSettings | None = None) -> dict:
        """指定摘要模型时一并使用其网关和密钥。"""
        changes = self._parameters()
        if profile:
            changes.update(model=profile.model, base_url=profile.base_url, api_key=profile.api_key)
        return changes
