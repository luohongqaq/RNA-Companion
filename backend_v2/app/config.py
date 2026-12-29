"""读取 V2 的运行配置并解析数据库路径。

应用容器使用这些配置装配服务。派发轮询间隔兼容原有环境变量。
"""

from pathlib import Path, PureWindowsPath
from typing import ClassVar, Literal, Self

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared import env_keys


V2_ROOT = Path(__file__).resolve().parents[1]
# 运行配置和设置页写的那个文件是同一个；路径只在这里定义一次。
ENV_FILE = V2_ROOT / ".env"
LOG_DATABASE_NAME = "logs.sqlite3"


class RuntimeSettings(BaseSettings):
    """定义并校验 V2 的运行配置。

    各模块自己的参数（例如回复的模型名与生成参数）在模块的 `config.py` 里，
    这里只留进程级的位置、连接与派发参数。
    """

    model_config = SettingsConfigDict(
        env_prefix="RNA_V2_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    port: int = Field(default=8766, ge=1, le=65535)
    # 允许跨域调用的前端来源，多个来源用英文逗号分隔；留空时拒绝所有跨域来源。
    cors_origins: str = "app://rna,http://localhost:5173,http://127.0.0.1:5173"
    # 可选的本机访问令牌，通常由 Electron 主进程启动时通过环境变量注入。
    # 留空时不校验令牌，便于本地独立调试；配置后业务接口必须携带 Bearer Token。
    api_token: SecretStr | None = None
    data_root: Path = Path("memory_record/database")
    db_name: str = "companion.db"
    qdrant_dir: Path | None = None
    log_db_path: Path | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # 派发器兜底轮询间隔，单位为秒。
    dispatch_polling_interval: float = Field(
        default=5.0, gt=0,
        validation_alias=AliasChoices(
            "RNA_V2_DISPATCH_POLLING_INTERVAL", "RNA_V2_DISPATCH_SCAN_INTERVAL",
            "dispatch_polling_interval", "dispatch_scan_interval",
        ),
    )
    # 角色包目录：每个子目录一个角色。默认在 V2 项目里，和最终形态一致。
    characters_dir: Path = Path("resources/characters")
    # 本地 DeepSeek 分词器目录：算 token 用，不下载模型。
    tokenizer_dir: Path = Path("resources/deepseek_v4_tokenizer")
    # 模型连接由设置页写入同一个 .env，三个包共用；回复自己的参数在 reply/config.py。
    reply_base_url: str = Field(
        default=env_keys.REPLY_BASE_URL_DEFAULT, validation_alias=env_keys.REPLY_BASE_URL,
    )
    reply_api_key: SecretStr | None = Field(
        default=None, validation_alias=env_keys.REPLY_API_KEY,
    )
    log_retention_days: int = Field(default=30, ge=1)

    @field_validator("reply_api_key", "api_token", mode="before")
    @classmethod
    def blank_api_key_is_missing(cls, value: object) -> object:
        """把空串当成未配置。

        .env 里写了 `RNA_REPLY_API_KEY=` 或 `RNA_V2_API_TOKEN=` 和完全没写是同一件事。
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("db_name")
    @classmethod
    def validate_db_name(cls, name: str) -> str:
        """校验业务库使用数据目录下的独立文件名。
        """
        if not name or name.endswith((" ", ".")) or PureWindowsPath(name).name != name:
            raise ValueError("业务库名必须是数据目录下的文件名。")
        return name

    @model_validator(mode="after")
    def validate_database_paths(self) -> Self:
        """确保业务库和日志库使用两个独立的路径。
        """
        if self.database_path.resolve() == self.log_database_path.resolve():
            raise ValueError("业务库和日志库不能指向同一个文件。")
        return self

    @property
    def allowed_cors_origins(self) -> list[str]:
        """将逗号分隔的跨域来源配置解析为去空白后的列表。
        """
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def data_dir(self) -> Path:
        """返回以 V2 项目目录为基准的绝对数据路径。
        """
        return (V2_ROOT / self.data_root).resolve()

    @property
    def database_path(self) -> Path:
        """返回业务数据库路径。
        """
        return self.data_dir / self.db_name

    @property
    def env_path(self) -> Path:
        """返回 V2 自身使用的 dotenv 路径。
        """
        # 模型设置写的就是这个文件：改动会保留其它行，不会碰运行配置。
        return ENV_FILE

    @property
    def tokenizer_path(self) -> Path:
        """返回以 V2 项目目录为基准的分词器目录。
        """
        return (V2_ROOT / self.tokenizer_dir).resolve()

    @property
    def characters_path(self) -> Path:
        """返回以 V2 项目目录为基准的角色根目录。
        """
        return (V2_ROOT / self.characters_dir).resolve()

    @property
    def qdrant_path(self) -> Path:
        """返回 V2 本地 Qdrant 目录。
        """
        if self.qdrant_dir is None:
            return self.data_dir / "qdrant"
        return (V2_ROOT / self.qdrant_dir).resolve()

    @property
    def log_database_path(self) -> Path:
        """返回覆盖路径，默认使用数据目录下的日志库。
        """
        if self.log_db_path is None:
            return self.data_dir / LOG_DATABASE_NAME
        return (V2_ROOT / self.log_db_path).resolve()


class Settings:
    """提供进程内共享的启动配置。"""

    _instance: ClassVar[RuntimeSettings | None] = None

    def __new__(cls) -> RuntimeSettings:
        """返回进程启动时创建的共享配置实例。
        """
        if cls._instance is None:
            cls._instance = RuntimeSettings()
        return cls._instance


# 模块首次导入时加载配置，后续调用 Settings() 复用此实例。
settings = Settings()
