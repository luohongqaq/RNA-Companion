"""对话模块的运行参数。

应用容器从环境和配置文件读取单轮输入上限，经运行时传给对话仓储。
收消息脚本在同一事务内计算已有和新增输入的总量，决定是否接受本次追加。
"""

from pathlib import Path
from typing import Self

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared import env_keys


class ConversationConfig(BaseSettings):
    """一轮里用户能说多少 token：按轮累计，超了在保存前拒绝。"""

    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    turn_input_limit: int = Field(
        default=4096, gt=0, validation_alias=env_keys.TURN_INPUT_TOKEN_LIMIT,
    )

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Self:
        """按 `.env` 和进程环境读出配置。

        进程环境优先于 `.env`，显式传入的字段又优先于两者。

        Args:
            env_file: dotenv 路径；None 表示只读进程环境。

        Returns:
            校验过的对话配置。

        Raises:
            ValidationError: 单轮上限不是正数。
        """

        return cls(_env_file=env_file)