"""读取记忆生成的开关、并发额度与登记节奏。

生成网关由应用容器提供，日记审核与事件合稿共用独立的审核连接和模型。
"""

from pathlib import Path
from typing import Self

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared import env_keys

from .domain.llm import MemoryLlmConfig


class MemoryConfig(BaseSettings):
    """记忆生成的开关、并发额度、登记节奏与模型参数。

    默认关闭。启用后应用同时登记并派发日记任务，审核必须配置独立密钥。
    审核独立选模型，沿用生成的超时和输出上限。

    Args:
        enabled: 是否启用记忆生成。
        pool_size: 记忆任务自己的并发额度。
        registration_batch_size: 每批最多消费多少个封存事件。
        registration_polling_interval: 登记补偿轮询间隔，单位为秒。
        generation_model: 生成用哪个模型。
        event_generation_count: 每个事件任务并行提取的候选份数。
        generation_temperature: 采样温度，留空时沿用模型默认值。
        generation_timeout_seconds: 一次生成的预算。
        generation_max_output_tokens: 输出上限，含推理 token。
        generation_reasoning_effort: 思考强度，None 表示请求中省略该参数。
        review_url: 审核网关地址。
        review_model: 审核模型名称。
        review_api_key: 审核专用密钥，未配置时不创建审核客户端。
        review_reasoning_effort: 审核思考强度，默认 low。
    """

    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    enabled: bool = Field(default=True, validation_alias=env_keys.MEMORY_ENABLED)
    # 记忆的池子和回复的前台槽、摘要的后台槽分开配：三种任务的延迟要求不一样。
    pool_size: int = Field(default=2, ge=1, validation_alias=env_keys.MEMORY_POOL_SIZE)
    event_generation_count: int = Field(default=3, ge=1, validation_alias=env_keys.MEMORY_EVENT_GENERATION_COUNT)
    # 每批最多处理几个待确认事件；和派发队列容量无关。
    registration_batch_size: int = Field(default=32, ge=1, validation_alias=env_keys.MEMORY_PAGE_SIZE)
    registration_polling_interval: float = Field(
        default=60.0, gt=0, validation_alias=env_keys.MEMORY_POLLING_INTERVAL,
    )
    topic_polling_interval: float = Field(
        default=300.0, gt=0, validation_alias=env_keys.MEMORY_TOPIC_POLLING_INTERVAL,
    )
    generation_model: str = Field(
        default="glm-5.3-flash", validation_alias=env_keys.MEMORY_GENERATION_MODEL,
    )
    generation_base_url: str | None = Field(
        default=None, validation_alias=env_keys.MEMORY_GENERATION_BASE_URL,
    )
    generation_api_key: SecretStr | None = Field(
        default=None, validation_alias=env_keys.MEMORY_GENERATION_API_KEY,
    )
    daily_model: str | None = Field(
        default=None, validation_alias=env_keys.MEMORY_DAILY_MODEL,
    )
    daily_base_url: str | None = Field(
        default=None, validation_alias=env_keys.MEMORY_DAILY_BASE_URL,
    )
    daily_api_key: SecretStr | None = Field(
        default=None, validation_alias=env_keys.MEMORY_DAILY_API_KEY,
    )
    daily_reasoning_effort: str | None = Field(
        default=None, validation_alias=env_keys.MEMORY_DAILY_REASONING_EFFORT,
    )
    generation_temperature: float | None = Field(
        default=None, ge=0, le=2, validation_alias=env_keys.MEMORY_GENERATION_TEMPERATURE,
    )
    generation_timeout_seconds: float = Field(
        default=300.0, gt=0, validation_alias=env_keys.MEMORY_GENERATION_TIMEOUT_SECONDS,
    )
    generation_max_output_tokens: int = Field(
        default=100000, gt=0, validation_alias=env_keys.MEMORY_GENERATION_MAX_OUTPUT_TOKENS,
    )
    generation_reasoning_effort: str | None = Field(
        default="low", validation_alias=env_keys.MEMORY_GENERATION_REASONING_EFFORT,
    )
    review_url: str = Field(default="https://api.deepseek.com", validation_alias=env_keys.REVIEW_URL)
    review_model: str = Field(default="deepseek-flash", validation_alias=env_keys.REVIEW_MODEL)
    review_api_key: SecretStr | None = Field(default=None, validation_alias=env_keys.REVIEW_API_KEY)
    review_reasoning_effort: str = Field(default="low", validation_alias=env_keys.REVIEW_REASONING_EFFORT)
    embedding_url: str = Field(
        default="https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1",
        validation_alias=env_keys.QWEN_API_URL,
    )
    embedding_model: str = Field(
        default="qwen3.7-text-embedding",
        validation_alias=AliasChoices(env_keys.QWEN_EMBEDDING_MODEL, env_keys.QWEN_EMBEDDING_MODEL_LEGACY),
    )
    embedding_api_key: SecretStr | None = Field(default=None, validation_alias=env_keys.QWEN_API_KEY)
    embedding_dimension: int = Field(default=1024, ge=64, validation_alias=env_keys.MEMORY_EMBEDDING_DIMENSION)
    embedding_timeout_seconds: float = Field(
        default=30.0, gt=0, validation_alias=env_keys.MEMORY_EMBEDDING_TIMEOUT_SECONDS,
    )
    embedding_batch_size: int = Field(
        default=10, ge=1, le=20, validation_alias=env_keys.MEMORY_EMBEDDING_BATCH_SIZE,
    )
    rerank_model: str = Field(default="qwen3.7-text-rerank", validation_alias=env_keys.QWEN_RERANK_MODEL)
    # 首屏和主动搜索每次合计最多送入精排的候选条数（每条对应一张事件卡、一个主题日块或纯概览）。
    online_rerank_limit: int = Field(
        default=24, ge=1, le=100, validation_alias=env_keys.MEMORY_ONLINE_RERANK_LIMIT,
    )

    @field_validator(
        "generation_base_url",
        "embedding_api_key",
        "generation_api_key",
        "daily_model",
        "daily_base_url",
        "daily_api_key",
        mode="before",
    )
    @classmethod
    def blank_optional_is_none(cls, value: object) -> object:
        """把空白覆盖值归一化为 None，缺省时沿用公共记忆或回复网关配置。"""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("generation_reasoning_effort", "daily_reasoning_effort", mode="before")
    @classmethod
    def normalize_reasoning_effort(cls, value: object) -> object:
        """把 off/none 转为 disabled，留空时返回 None。"""
        if value is None:
            return None
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if not cleaned:
                return None
            if cleaned in ("off", "none"):
                return "disabled"
            return cleaned
        return value

    def review_config(self) -> MemoryLlmConfig:
        """读取审核模型的调用参数。

        Returns:
            使用独立模型名和思考强度、沿用生成超时和输出上限的配置。
        """
        return MemoryLlmConfig(
            model=self.review_model,
            reasoning_effort=self.review_reasoning_effort,
            timeout_seconds=self.generation_timeout_seconds,
            max_output_tokens=self.generation_max_output_tokens,
        )

    def llm_config(self) -> MemoryLlmConfig:
        """把配置转成一次生成用的模型参数。

        Returns:
            模型名、超时、输出上限与思考强度。
        """

        return MemoryLlmConfig(
            model=self.generation_model,
            temperature=self.generation_temperature,
            timeout_seconds=self.generation_timeout_seconds,
            max_output_tokens=self.generation_max_output_tokens,
            reasoning_effort=self.generation_reasoning_effort,
        )

    def daily_llm_config(self) -> MemoryLlmConfig:
        """读取日记生成专用的模型参数，未单独配置时沿用通用记忆生成参数。

        Returns:
            日记生成使用的模型名、超时、输出上限与思考强度。
        """
        return MemoryLlmConfig(
            model=self.daily_model or self.generation_model,
            temperature=self.generation_temperature,
            timeout_seconds=self.generation_timeout_seconds,
            max_output_tokens=self.generation_max_output_tokens,
            reasoning_effort=(
                self.daily_reasoning_effort
                if self.daily_reasoning_effort is not None
                else self.generation_reasoning_effort
            ),
        )

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Self:
        """按 `.env` 和进程环境读出配置。

        进程环境优先于 `.env`，显式传入的字段又优先于两者。

        Args:
            env_file: dotenv 路径；None 表示只读进程环境。

        Returns:
            校验过的记忆配置。

        Raises:
            ValidationError: 并发额度、页大小或轮询间隔越界。
        """

        return cls(_env_file=env_file)
