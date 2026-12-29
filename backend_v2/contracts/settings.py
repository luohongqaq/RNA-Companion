"""定义模型连接、用途分配、业务参数以及旧版设置接口的局部更新与只读视图。

路由和设置服务共用 ModelPurpose。ModelSettingsUpdate 用 UNSET 区分未提交与显式清空，
密钥字段不参与对象的调试表示。SettingsView 仅说明密钥是否配置。配置文件键名、
环境覆盖和启动快照比较由设置模块处理。
"""

from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from shared.errors import InvalidInputError


__all__ = [
    "ModelPurpose", "ModelSettingsUpdate", "SettingsView", "UNSET", "Unset",
    "ProviderSettings", "ModelBinding", "ModelConnectionSettings", "VectorConnectionSettings",
    "UserSettingsSnapshot", "SettingsPlan",
]

ModelPurpose = Literal["reply", "default"]


class Unset:
    """标记字段未在更新请求中出现。"""

    def __repr__(self) -> str:
        """在日志与调试输出中显示为 UNSET。"""
        return "UNSET"


UNSET = Unset()


@dataclass(frozen=True, slots=True)
class ModelSettingsUpdate:
    """一次模型设置的更新请求。

    三种字段状态互不混淆：UNSET 表示不改，None 表示显式清空（只有密钥允许），
    字符串表示改成该值。取值校验在构造时完成一次。

    Attributes:
        version: 客户端读取设置时获得的乐观锁版本号。
        base_url: 新的模型接口地址；为 UNSET 时保持不变。
        model: 新的模型名称；为 UNSET 时保持不变。
        api_key: 新的接口密钥；为 None 时显式清空，为 UNSET 时保持不变。
    """

    version: str
    base_url: str | None | Unset = UNSET
    model: str | None | Unset = UNSET
    api_key: str | None | Unset = field(default=UNSET, repr=False)

    def __post_init__(self) -> None:
        """校验版本、字段状态和取值。

        Raises:
            InvalidInputError: 版本为空、没有任何字段、取值非法，或清空了不允许清空的字段。
        """
        if not isinstance(self.version, str) or not self.version.strip():
            raise InvalidInputError("版本号不能为空")
        given = [name for name in ("base_url", "model", "api_key")
                 if getattr(self, name) is not UNSET]
        if not given:
            raise InvalidInputError("请至少提供一个有效配置字段")
        for name in given:
            value = getattr(self, name)
            if value is None:
                # 只有密钥可以显式清空；地址和模型名清空后没有可用含义。
                if name != "api_key":
                    raise InvalidInputError("地址和模型名称不能为空")
                continue
            if (not value.strip() or len(value) > 4096
                    or any(ord(char) < 32 or ord(char) == 127 for char in value) or "${" in value):
                raise InvalidInputError("模型配置字段包含无效字符或长度无效")
            if name in {"base_url", "model"} and value != value.strip():
                raise InvalidInputError("地址和模型名称首尾不能有空白")
            if name == "base_url" and not self._is_http_address(value):
                raise InvalidInputError("模型地址必须是有效的 HTTP 或 HTTPS 地址")

    @staticmethod
    def _is_http_address(value: str) -> bool:
        """判断字符串是不是可用的 HTTP 地址。

        Args:
            value: 待检查的地址。

        Returns:
            协议为 http/https、有主机名、不带凭据与查询串，且端口不为 0 时为 True。
        """
        try:
            address = urlsplit(value)
            return (address.scheme in {"http", "https"} and bool(address.hostname)
                    and address.username is None and address.password is None
                    and not address.query and not address.fragment and address.port != 0)
        except ValueError:
            # 端口不是数字时，urlsplit 要到访问 port 才抛错。
            return False


@dataclass(frozen=True)
class ProviderSettings:
    """模型厂商配置：地址和密钥只保存一份，供多个用途按模型名复用。"""

    name: str
    base_url: str
    api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """校验厂商名称、服务地址和密钥格式。"""
        if not self.name.strip() or len(self.name) > 80:
            raise InvalidInputError("请填写 1 到 80 字的厂商名称")
        ModelSettingsUpdate("provider", base_url=self.base_url, api_key=self.api_key)

    @classmethod
    def from_update(
        cls, *, name: str, base_url: str, api_key: str | None | Unset,
        previous: "ProviderSettings | None",
    ) -> "ProviderSettings":
        """省略密钥时只允许同地址继承旧密钥，显式清空或替换时使用新值。"""
        if isinstance(api_key, Unset):
            api_key = None
            if previous is not None:
                if previous.api_key and previous.base_url != base_url:
                    raise InvalidInputError("切换服务地址时请重新填写密钥或明确清除")
                api_key = previous.api_key
        return cls(name, base_url, api_key)


@dataclass(frozen=True)
class ModelBinding:
    """某个业务用途对厂商和具体模型名称的绑定。"""

    provider_id: str
    model: str

    def __post_init__(self) -> None:
        """校验厂商标识和模型名称非空合法。"""
        if not isinstance(self.provider_id, str) or not self.provider_id.strip():
            raise InvalidInputError("请选择有效的模型厂商")
        ModelSettingsUpdate("binding", model=self.model)


@dataclass(frozen=True)
class ModelConnectionSettings:
    """可在多个用途复用的连接，密钥只供运行时使用。"""

    name: str
    base_url: str
    model: str
    api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """沿用已有连接规则，不允许把密钥写入地址。"""
        if not self.name.strip() or len(self.name) > 80:
            raise InvalidInputError("请填写 1 到 80 字的连接名称")
        ModelSettingsUpdate("profile", self.base_url, self.model, self.api_key)

    @classmethod
    def from_update(
        cls, *, name: str, base_url: str, model: str, api_key: str | None | Unset,
        previous: "ModelConnectionSettings | None",
    ) -> "ModelConnectionSettings":
        """省略密钥时只允许同地址继承旧密钥，显式清空或替换时使用新值。"""
        if isinstance(api_key, Unset):
            api_key = None
            if previous is not None:
                if previous.api_key and previous.base_url != base_url:
                    raise InvalidInputError("切换服务地址时请重新填写密钥或明确清除")
                api_key = previous.api_key
        return cls(name, base_url, model, api_key)


@dataclass(frozen=True)
class VectorConnectionSettings:
    """成对保存向量与重排的网关和密钥，模型与维度仍由运行环境决定。"""

    base_url: str
    api_key: str = field(repr=False)

    def __post_init__(self) -> None:
        """沿用模型连接校验，避免地址包含凭证。"""
        ModelSettingsUpdate("vector", base_url=self.base_url, api_key=self.api_key)


@dataclass(frozen=True)
class UserSettingsSnapshot:
    """同一文件版本中用户指定的厂商、用途模型绑定和业务参数覆盖值。"""

    version: str
    providers: dict[str, ProviderSettings]
    assignments: dict[str, ModelBinding]
    values: dict[str, int | float | bool | str | None]
    voice_key: str | None = field(default=None, repr=False)
    vector: VectorConnectionSettings | None = None


@dataclass(frozen=True)
class SettingsPlan:
    """已按业务分组的装配参数，供容器构造各模块的运行配置。"""

    fields: dict[str, tuple[str, ...]]
    changes: dict[str, dict] = field(repr=False)
    reply: ModelConnectionSettings | None
    recall_enabled: bool
    search: ModelConnectionSettings | None
    summary: ModelConnectionSettings | None
    chat_only: ModelConnectionSettings | None = None


@dataclass(frozen=True, slots=True)
class SettingsView:
    """设置页读到的只读视图：保存值、生效值、覆盖标记和重启提示。

    Attributes:
        base_url: 配置文件中保存的模型接口地址。
        model: 配置文件中保存的模型名称。
        api_key_configured: 配置文件中是否已配置密钥。
        effective_base_url: 当前进程实际生效的模型接口地址。
        effective_model: 当前进程实际生效的模型名称。
        effective_api_key_configured: 当前进程实际生效的配置是否包含密钥。
        overridden_fields: 被环境变量覆盖的配置字段名元组。
        restart_required: 保存值与当前生效值存在差异、需要重启进程才能生效时为 True。
        version: 当前设置快照的乐观锁版本号。
    """

    base_url: str
    model: str
    api_key_configured: bool
    effective_base_url: str
    effective_model: str
    effective_api_key_configured: bool
    overridden_fields: tuple[str, ...]
    restart_required: bool
    version: str
