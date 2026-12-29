"""提供模型连接与运行时偏好设置服务。

应用从包根构建设置服务。模型用途、更新命令与装配参数通过 contracts.settings 公开，
配置读取、密钥处理与更新规则由模块内部管理。
"""

from pathlib import Path

from .service import SettingsService
from .settings_store_dotenv import DotenvSettingsStore


__all__ = ["SettingsService", "build_settings_service"]


def build_settings_service(env_path: Path) -> SettingsService:
    """用指定的配置文件创建服务，并记下当前的生效设置作为启动快照。

    Args:
        env_path: dotenv 配置文件路径。

    Returns:
        已记录启动快照的设置服务。
    """
    # 读盘只在装配时发生一次；服务之后的 get() 各自读取当前文件，用来发现外部改动。
    store = DotenvSettingsStore(env_path)
    return SettingsService(store, SettingsService.capture_startup(store))
