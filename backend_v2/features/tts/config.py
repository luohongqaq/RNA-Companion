"""读取语音合成（TTS）模块的引擎连接与口语处理配置。

由 `features/tts/runtime.py` 与 `app/container.py` 在启动阶段加载，只负责
环境级开关和引擎连接参数；各角色专属音色参数由 SQLite 音色档案表管理。
"""

from pathlib import Path
from typing import Self

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared import env_keys


class TtsConfig(BaseSettings):
    """语音合成模块的运行时配置。

    Attributes:
        enabled: 是否启用语音合成功能，默认 False。
        stub: 是否强制使用内置静音占位引擎（用于无本地 GPU 时的开发联调），默认 False。
        gpt_sovits_base_url: 本地 GPT-SoVITS (`api_v2.py`) HTTP 服务基地址。
        gpt_sovits_timeout_seconds: 单次调用 GPT-SoVITS 合成或切换权重的超时上限（秒）。
        sbv2_base_url: 本地 Style-Bert-VITS2 (`server_fastapi.py`) HTTP 服务基地址。
        sbv2_timeout_seconds: 单次调用 Style-Bert-VITS2 合成的超时上限（秒）。
        qwen_base_url: 阿里云百炼 DashScope 原生接口基地址（默认国内北京地域）。
        qwen_api_key: 云端 Qwen-TTS 鉴权密钥；未单独配置时自动回退复用 `QWEN_API_KEY`。
        qwen_timeout_seconds: 单次调用云端 Qwen-TTS 合成与下载音频的超时上限（秒）。
        strip_parenthetical: 口语清洗时是否去除括号包裹的旁白或独白，默认 False（保留独白）。
        max_text_length: 单次送入引擎的最大口语字符数上限，防止超长文本阻塞推理。
    """

    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    enabled: bool = Field(default=False, validation_alias=env_keys.TTS_ENABLED)
    stub: bool = Field(default=False, validation_alias=env_keys.TTS_STUB)
    gpt_sovits_base_url: str = Field(
        default="http://127.0.0.1:9880",
        validation_alias=env_keys.TTS_GPT_SOVITS_BASE_URL,
    )
    gpt_sovits_timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        validation_alias=env_keys.TTS_GPT_SOVITS_TIMEOUT_SECONDS,
    )
    sbv2_base_url: str = Field(
        default="http://127.0.0.1:5000",
        validation_alias=env_keys.TTS_SBV2_BASE_URL,
    )
    sbv2_timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        validation_alias=env_keys.TTS_SBV2_TIMEOUT_SECONDS,
    )
    qwen_base_url: str = Field(
        default="https://dashscope.aliyuncs.com/api/v1",
        validation_alias=env_keys.TTS_QWEN_BASE_URL,
    )
    qwen_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(env_keys.TTS_QWEN_API_KEY, env_keys.QWEN_API_KEY),
    )
    qwen_timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        validation_alias=env_keys.TTS_QWEN_TIMEOUT_SECONDS,
    )
    strip_parenthetical: bool = Field(
        default=False,
        validation_alias=env_keys.TTS_STRIP_PARENTHETICAL,
    )
    max_text_length: int = Field(
        default=2000,
        gt=0,
        validation_alias=env_keys.TTS_MAX_TEXT_LENGTH,
    )

    @field_validator("gpt_sovits_base_url", "sbv2_base_url", "qwen_base_url", mode="before")
    @classmethod
    def normalize_base_url(cls, value: object) -> object:
        """去除基地址首尾空白与末尾斜杠，便于后续统一拼接接口路径。"""
        if isinstance(value, str):
            cleaned = value.strip().rstrip("/")
            if not cleaned:
                raise ValueError("语音合成服务地址不能为空。")
            return cleaned
        return value

    @field_validator("qwen_api_key", mode="before")
    @classmethod
    def normalize_optional_api_key(cls, value: object) -> object:
        """将纯空白 API Key 规范化为 None，避免误判为已配置密钥。"""
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    def qwen_api_key_value(self) -> str | None:
        """返回明文云端 Qwen-TTS API Key；未配置时返回 None。"""
        if self.qwen_api_key is None:
            return None
        cleaned = self.qwen_api_key.get_secret_value().strip()
        return cleaned or None

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Self:
        """按 `.env` 文件和进程环境读取语音合成配置。

        Args:
            env_file: dotenv 文件路径；None 表示只读取进程环境。

        Returns:
            校验后的语音合成配置对象。
        """
        return cls(_env_file=env_file)
