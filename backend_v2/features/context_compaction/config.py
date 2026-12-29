"""读取并校验窗口额度、交接水位与摘要模型参数。

应用启动时提供配置来源，压缩运行时据此构造交接策略和模型配置。
这里检查比例与取值范围，实际窗口是否需要交接由领域策略判断。
"""

from typing import Self

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared import env_keys


class CompactionConfig(BaseSettings):
    """窗口额度、交接水位和摘要模型参数。

    环境变量沿用 `RNA_V2_HANDOFF_*` 与旧的 `RNA_V2_HANDOFF_SUMMARY_*` 名字，
    键名不改；`.env` 仍由应用启动时读一次。
    """

    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    window_tokens: int = Field(
        default=8192, gt=0, validation_alias=env_keys.HANDOFF_WINDOW_TOKENS,
    )
    prepare_ratio: float = Field(
        default=0.80, gt=0, lt=1, validation_alias=env_keys.HANDOFF_PREPARE_RATIO,
    )
    hard_ratio: float = Field(
        default=0.95, gt=0, le=1, validation_alias=env_keys.HANDOFF_HARD_RATIO,
    )
    retain_turns: int = Field(
        default=4, ge=0, validation_alias=env_keys.HANDOFF_RETAIN_TURNS,
    )
    summary_ratio: float = Field(
        default=0.20, gt=0, lt=1, validation_alias=env_keys.HANDOFF_SUMMARY_RATIO,
    )
    base_url: str | None = Field(
        default=None, validation_alias=env_keys.COMPACTION_BASE_URL,
    )
    api_key: SecretStr | None = Field(
        default=None, validation_alias=env_keys.COMPACTION_API_KEY,
    )
    model: str = Field(
        default="glm-5.4",
        validation_alias=AliasChoices(
            env_keys.COMPACTION_MODEL, env_keys.COMPACTION_MODEL_LEGACY,
        ),
    )
    timeout_seconds: float = Field(
        default=90.0, gt=0,
        validation_alias=AliasChoices(
            env_keys.COMPACTION_TIMEOUT_SECONDS, env_keys.COMPACTION_TIMEOUT_SECONDS_LEGACY,
        ),
    )
    max_output_tokens: int = Field(
        default=20000, gt=0,
        validation_alias=AliasChoices(
            env_keys.COMPACTION_MAX_OUTPUT_TOKENS,
            env_keys.COMPACTION_MAX_OUTPUT_TOKENS_LEGACY,
        ),
    )
    reasoning_effort: str | None = Field(
        default="low",
        validation_alias=AliasChoices(
            env_keys.COMPACTION_REASONING_EFFORT,
            env_keys.COMPACTION_REASONING_EFFORT_LEGACY,
        ),
    )

    @field_validator("base_url", "api_key", mode="before")
    @classmethod
    def blank_optional_is_none(cls, value: object) -> object:
        """把空白覆盖值归一化为 None，缺省时沿用回复网关配置。"""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def validate_ratios(self) -> Self:
        """确保准备水位低于硬线。

        Raises:
            ValueError: 两条水位顺序反了。
        """
        if not self.prepare_ratio < self.hard_ratio:
            raise ValueError("交接的准备比例必须小于硬线。")
        return self