"""定义模型连接的保存值、环境覆盖和重启判断规则。

设置服务在这里将已校验的更新映射为文件键值，按环境覆盖计算生效值。
含密钥的保存值只在模块内流转，对外返回只读视图。

术语：
- 文件键值：从 .env 解析出的 key → value，键名统一大写。
- 保存值：某个用途在文件里写着的地址、模型和密钥。
- 生效值：保存值叠加进程环境变量后，当前真正使用的设置。
- 视图：设置页读到的只读投影。
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from contracts.settings import UNSET, ModelPurpose, ModelSettingsUpdate, SettingsView
from shared import env_keys


@dataclass(frozen=True, slots=True)
class PurposeDefaults:
    """一种模型用途的环境变量前缀与缺省值。

    Attributes:
        prefix: 该用途对应环境变量的前缀字符串。
        base_url: 未显式配置时的默认模型接口地址。
        model: 未显式配置时的默认模型名称。
    """

    prefix: str
    base_url: str
    model: str

    @property
    def environment_keys(self) -> dict[str, str]:
        """返回三个连接字段对应的环境变量名。

        Returns:
            字段名到环境变量名的映射，顺序为 base_url、model、api_key。
        """
        return {
            "base_url": self.prefix + "BASE_URL",
            "model": self.prefix + "MODEL",
            "api_key": self.prefix + "API_KEY",
        }


# 缺省值就是没有显式配置的安装实际生效的值；改 shared/env_keys.py 等于改它们。
PURPOSES: dict[ModelPurpose, PurposeDefaults] = {
    "reply": PurposeDefaults(
        env_keys.REPLY_PREFIX, env_keys.REPLY_BASE_URL_DEFAULT, env_keys.REPLY_MODEL_DEFAULT,
    ),
    "default": PurposeDefaults(
        env_keys.DEFAULT_PURPOSE_PREFIX,
        env_keys.DEFAULT_PURPOSE_BASE_URL,
        env_keys.DEFAULT_PURPOSE_MODEL,
    ),
}


@dataclass(frozen=True, slots=True)
class SavedApiKey:
    """仅供判断密钥是否改变，避免在设置值和密钥本身的文本表示中暴露原文。

    Attributes:
        _value: 隐藏在 `repr` 之外的密钥原文。
    """

    _value: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class SavedSettings:
    """文件里保存的一组连接设置，以及读取时那份文件的版本。

    Attributes:
        base_url: 模型接口地址。
        model: 模型名称。
        api_key: 封装后的密钥对象；未配置时为 None。
        version: 读取该组设置时对应的配置文件版本号。
    """

    base_url: str
    model: str
    api_key: SavedApiKey | None = field(repr=False)
    version: str

    @classmethod
    def from_file(
        cls, purpose: ModelPurpose, file_values: Mapping[str, str | None], version: str,
    ) -> "SavedSettings":
        """按用途从文件键值取出保存值。

        Args:
            purpose: 模型用途，决定读取哪组环境变量名。
            file_values: 文件解析出的键值，键名已大写。
            version: 该文件内容的版本号。

        Returns:
            保存值；缺键时用缺省值，显式空值原样保留。
        """
        defaults = PURPOSES[purpose]
        saved_base_url = file_values.get(defaults.prefix + "BASE_URL")
        saved_model = file_values.get(defaults.prefix + "MODEL")
        saved_api_key = file_values.get(defaults.prefix + "API_KEY")
        # 缺键回落到缺省值；显式空值（KEY=）原样保留，两者语义不同。
        # 密钥例外：空串与缺键都算未配置，空密钥没有可用含义。
        return cls(
            base_url=defaults.base_url if saved_base_url is None else saved_base_url,
            model=defaults.model if saved_model is None else saved_model,
            api_key=SavedApiKey(saved_api_key) if saved_api_key else None,
            version=version,
        )

    def apply_environment(
        self, environment: Mapping[str, str], keys: Mapping[str, str],
    ) -> tuple["SavedSettings", tuple[str, ...]]:
        """把进程环境变量叠加到这份设置上。

        Args:
            environment: 进程环境快照，键名已大写。
            keys: 字段名到环境变量名的映射。

        Returns:
            生效值，以及被环境变量覆盖的字段名（按 keys 的顺序）。
        """
        # 只认大写键名：Windows 的环境变量大小写不敏感，统一大写才不会把同一个变量算两次。
        overrides = {field: environment[key] for field, key in keys.items() if key in environment}
        api_key = self.api_key
        # 环境变量设成空串表示本次不提供密钥：只影响生效值，不动文件里的保存值。
        if "api_key" in overrides:
            api_key = SavedApiKey(overrides["api_key"]) if overrides["api_key"] else None
        effective = replace(
            self,
            base_url=overrides.get("base_url", self.base_url),
            model=overrides.get("model", self.model),
            api_key=api_key,
        )
        return effective, tuple(overrides)

    def same_connection(self, other: "SavedSettings") -> bool:
        """判断两处设置是否连到同一个服务，忽略文件版本。

        Args:
            other: 另一处设置。

        Returns:
            地址、模型和密钥都相同时为 True。
        """
        # 不比 version：改注释也会换版本，比它会让每次保存都提示重启。
        return (self.base_url, self.model, self.api_key) == (
            other.base_url, other.model, other.api_key,
        )

    @staticmethod
    def file_changes(purpose: ModelPurpose, update: ModelSettingsUpdate) -> dict[str, str]:
        """把已校验的字段投影成"环境变量名 → 新值"。

        Args:
            purpose: 模型用途，决定写入哪组环境变量。
            update: 已校验的局部更新。

        Returns:
            键为环境变量名；显式清空写成空串，保留原有键名。
        """
        keys = PURPOSES[purpose].environment_keys
        changes: dict[str, str] = {}
        for name in ("base_url", "model", "api_key"):
            value = getattr(update, name)
            if value is UNSET:
                continue
            changes[keys[name]] = "" if value is None else value
        return changes

    def to_view(
        self, *, purpose: ModelPurpose,
        environment: Mapping[str, str], startup: "SavedSettings",
    ) -> SettingsView:
        """由保存值算出视图。

        Args:
            purpose: 模型用途。
            environment: 进程环境快照。
            startup: 本次进程启动时生效的连接。

        Returns:
            面向设置页的只读视图；密钥只暴露是否配置。
        """
        effective, overridden = self.apply_environment(environment, PURPOSES[purpose].environment_keys)
        # 只看生效值：保存值改了但被环境变量盖住时，重启也不会生效，不该提示重启。
        return SettingsView(
            base_url=self.base_url,
            model=self.model,
            api_key_configured=self.api_key is not None,
            effective_base_url=effective.base_url,
            effective_model=effective.model,
            effective_api_key_configured=effective.api_key is not None,
            overridden_fields=overridden,
            restart_required=not effective.same_connection(startup),
            version=self.version,
        )
