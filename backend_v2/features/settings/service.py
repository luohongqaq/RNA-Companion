"""保存模型连接、用途分配和业务参数。

设置服务将表单转换为装配参数，容器校验各模块配置并切换运行时。
旧版模型接口仍结合启动快照判断是否需要重启。文件读写由仓储完成。
"""

import json
from collections.abc import Mapping
from os import environ

from contracts.settings import (
    ModelBinding, ModelPurpose, ModelSettingsUpdate, ProviderSettings, SettingsPlan, SettingsView,
    UserSettingsSnapshot, VectorConnectionSettings,
)
from shared.errors import InvalidStateError

from .domain.connection_rules import PURPOSES, SavedSettings
from .domain.user_settings import UserSettings
from .settings_store import SettingsStore


class SettingsService:
    """读写偏好设置、准备运行参数并兼容原有的模型连接接口。"""

    def __init__(self, store: SettingsStore, startup: Mapping[ModelPurpose, SavedSettings]):
        """保存配置读写入口和启动时的连接。

        Args:
            store: 配置文件的读写入口。
            startup: 两种用途在本次进程启动时生效的设置。
        """
        self._store = store
        self._startup = dict(startup)

    @staticmethod
    def prepare(preferences: UserSettingsSnapshot) -> SettingsPlan:
        """按各模块允许的字段拆分表单，生成容器可用的装配参数。"""
        settings = UserSettings.from_preferences(preferences)
        return settings.to_plan()

    def preferences(self) -> UserSettingsSnapshot:
        """从同一份快照恢复设置页覆盖值。"""
        values, version = self._store.read()
        try:
            data = json.loads(values.get("RNA_V2_PREFERENCES") or "{}")
            providers = {
                identifier: ProviderSettings(**item)
                for identifier, item in data.get("providers", {}).items()
            }
            assignments = {
                role: ModelBinding(**item)
                for role, item in data.get("assignments", {}).items()
            }
            return UserSettingsSnapshot(
                version=version,
                providers=providers,
                assignments=assignments,
                values=data.get("values", {}),
                voice_key=data.get("voice_key"),
                vector=VectorConnectionSettings(**data["vector"]) if data.get("vector") else None,
            )
        except (TypeError, ValueError, AttributeError):
            raise InvalidStateError("无法解析 RNA_V2_PREFERENCES 配置") from None

    async def save_preferences(self, preferences: UserSettingsSnapshot) -> str:
        """把已校验的完整覆盖值一次写回，沿用旧接口的版本检查和原子替换。"""
        data = {
            "providers": {
                key: {"name": item.name, "base_url": item.base_url, "api_key": item.api_key}
                for key, item in preferences.providers.items()
            },
            "assignments": {
                role: {"provider_id": binding.provider_id, "model": binding.model}
                for role, binding in preferences.assignments.items()
            },
            "values": preferences.values,
            "voice_key": preferences.voice_key,
            "vector": None if preferences.vector is None else {
                "base_url": preferences.vector.base_url, "api_key": preferences.vector.api_key,
            },
        }
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False).replace("$", r"\u0024")
        _, version = await self._store.write(preferences.version, {"RNA_V2_PREFERENCES": raw})
        return version

    @classmethod
    def capture_startup(cls, store: SettingsStore) -> dict[ModelPurpose, SavedSettings]:
        """读一次配置文件，记下两种用途当前的生效设置。

        Args:
            store: 配置文件的读取入口。

        Returns:
            用途到启动设置的映射，供进程生命周期内比较重启提示。
        """
        # 两种用途共用同一次读取：分两次读的话，两次之间文件被改会让启动快照自相矛盾。
        environment = cls._read_environment()
        file_values, version = store.read()
        startup: dict[ModelPurpose, SavedSettings] = {}
        for purpose in PURPOSES:
            saved = SavedSettings.from_file(purpose, file_values, version)
            # 启动快照只需要生效值，被覆盖的字段名在这里用不上。
            startup[purpose] = saved.apply_environment(environment, PURPOSES[purpose].environment_keys)[0]
        return startup

    def get(self, purpose: ModelPurpose) -> SettingsView:
        """返回指定用途的保存值、生效值和重启提示。

        Args:
            purpose: 模型用途。

        Returns:
            设置页的只读视图。
        """
        # 每次读盘不缓存：外部改完 .env 后刷新设置页就能看到新值。
        file_values, version = self._store.read()
        return self._build_view(purpose, file_values, version)

    async def update(
        self, purpose: ModelPurpose, update: ModelSettingsUpdate,
    ) -> SettingsView:
        """按请求版本写入新值，并返回写入后的视图。

        Args:
            purpose: 模型用途。
            update: 包含读取版本和本次提交字段的更新命令。

        Returns:
            写入后的只读视图。

        Raises:
            InvalidStateError: 请求版本与文件当前版本不一致，本次不写入。
        """
        # 版本比较在 store 内完成：比较与写入必须是一段连续逻辑，否则中间会被插队。
        file_values, version = await self._store.write(update.version, SavedSettings.file_changes(purpose, update))
        # 用写入返回的内容算视图，不再读一次盘：避免刚写完又被外部改动时提示错乱。
        return self._build_view(purpose, file_values, version)

    @staticmethod
    def _read_environment() -> dict[str, str]:
        """读取一份进程环境快照，键名统一为大写。

        Returns:
            大写键名的环境变量副本。
        """
        # 每次调用都重新取：测试会改环境，运行期也可能被外部改动，不能缓存。
        return {key.upper(): value for key, value in environ.items()}

    def _build_view(self, purpose: ModelPurpose, file_values: Mapping[str, str | None], version: str) -> SettingsView:
        """由一份文件内容算出该用途的视图。

        Args:
            purpose: 模型用途。
            file_values: 文件解析出的键值。
            version: 该文件内容的版本号。

        Returns:
            设置页的只读视图。
        """
        saved = SavedSettings.from_file(purpose, file_values, version)
        return saved.to_view(
            purpose=purpose,
            environment=self._read_environment(), startup=self._startup[purpose],
        )
