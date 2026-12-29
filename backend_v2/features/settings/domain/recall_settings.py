"""管理在线召回开关及八个用户可调参数。

只有召回开放时限，两个选材分支共享强制交卷配置。其余流程保持原有时间规则。
"""

from dataclasses import dataclass

from contracts.settings import UNSET, Unset
from shared.errors import InvalidInputError

from .parameter_settings import ParameterSettings


@dataclass(frozen=True, kw_only=True)
class RecallSettings(ParameterSettings):
    """召回开关供容器装配，五项时限与三项数量供召回模块使用。"""

    switches = ("enabled",)
    enabled: bool = True
    total_timeout_seconds: float | Unset = UNSET
    query_generation_timeout_seconds: float | Unset = UNSET
    search_timeout_seconds: float | Unset = UNSET
    forced_submission_timeout_seconds: float | Unset = UNSET
    summary_timeout_seconds: float | Unset = UNSET
    max_selection_steps: int | Unset = UNSET
    finish_selection_max_items: int | Unset = UNSET
    user_profile_selection_max_items: int | Unset = UNSET

    def __post_init__(self) -> None:
        """禁止用数字或字符串代替召回开关。"""
        super().__post_init__()
        if type(self.enabled) is not bool:
            raise InvalidInputError("召回开关必须为布尔值")

    def to_overrides(self) -> dict:
        """显式设置交卷时限时同时覆盖画像分支，否则保留各自的启动值。"""
        changes = self._parameters()
        if self.forced_submission_timeout_seconds is not UNSET:
            changes["user_profile_forced_submission_timeout_seconds"] = self.forced_submission_timeout_seconds
        return changes
