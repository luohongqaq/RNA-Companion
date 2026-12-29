"""读取回复模型、生成参数、超时和输入上限。

应用启动时读取本模块配置，运行时据此选择占位或真实生成器。多个用途共用的连接地址和密钥
由应用配置提供，模型客户端的创建与关闭交给 runtime.py。
"""

from pathlib import Path
from typing import Self

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared import env_keys


class ReplyConfig(BaseSettings):
    """回复的模型名、生成参数、超时与输入上限。

    连接地址和密钥留在根配置：设置页写的是同一组键，三个包共用同一条连接。
    这里只读回复自己的参数，环境变量名沿用 `RNA_V2_REPLY_*` 与 `RNA_REPLY_*`。
    """

    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    # 占位生成器：打开后用固定回复把链路跑通，不需要模型密钥。
    stub: bool = Field(default=False, validation_alias=env_keys.REPLY_STUB)
    # 一次生成的预算；超时按失败收尾并进入重试。
    timeout_seconds: float = Field(
        default=90.0, gt=0, validation_alias=env_keys.REPLY_TIMEOUT_SECONDS,
    )
    # 一次生成的输入上限（真实 token）；默认不限制，超过时让这次生成失败并说明原因。
    input_token_limit: int | None = Field(
        default=None, gt=0, validation_alias=env_keys.REPLY_INPUT_TOKEN_LIMIT,
    )
    model: str = Field(
        default=env_keys.REPLY_MODEL_DEFAULT,
        min_length=1,
        validation_alias=env_keys.REPLY_MODEL,
    )
    temperature: float | None = Field(
        default=1.0, ge=0, le=2, validation_alias=env_keys.REPLY_TEMPERATURE,
    )
    # 输出上限也决定交接待走的尾部最大能有多大；上限外的值只会在服务端被拒绝。
    max_output_tokens: int | None = Field(
        default=2048, gt=0, le=20000, validation_alias=env_keys.REPLY_MAX_OUTPUT_TOKENS,
    )
    # 思考强度：low / high / max；留空或 off 表示关闭思考（有的模型始终思考，不支持关闭）。
    reasoning_effort: str | None = Field(
        default="low", validation_alias=env_keys.REPLY_REASONING_EFFORT,
    )

    @field_validator("reasoning_effort", mode="before")
    @classmethod
    def blank_effort_means_off(cls, value: object) -> object:
        """允许用空值、none、off 表示关闭思考。

        只在模型支持关闭时才有意义：GLM 这类模型始终思考，写 off 会被服务端拒绝。
        """
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("", "none", "off"):
                return None
            return text
        return value

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Self:
        """按 `.env` 和进程环境读出配置。

        进程环境优先于 `.env`，显式传入的字段又优先于两者。

        Args:
            env_file: dotenv 路径；None 表示只读进程环境。

        Returns:
            校验过的回复配置。

        Raises:
            ValidationError: 模型名为空、超时不是正数、输出上限越界等。
        """

        return cls(_env_file=env_file)
