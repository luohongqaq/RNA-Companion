"""定义模型设置的 HTTP 请求与响应。"""

from pydantic import BaseModel, ConfigDict, Field, SecretStr


class ModelSettingsResponse(BaseModel):
    """模型设置的只读视图；密钥只暴露是否已配置。

    Attributes:
        base_url: 配置文件中保存的模型接口地址。
        model: 配置文件中保存的模型名称。
        api_key_configured: 配置文件中是否已配置密钥。
        effective_base_url: 当前进程实际生效的模型接口地址。
        effective_model: 当前进程实际生效的模型名称。
        effective_api_key_configured: 当前进程实际生效配置是否包含密钥。
        overridden_fields: 被环境变量覆盖的字段名元组。
        restart_required: 保存值与生效值不同、是否需要重启才能生效。
        version: 当前设置文件的乐观锁版本号。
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


class ModelSettingsUpdateRequest(BaseModel):
    """一次更新请求；未出现的字段保持原值。

    version 必须与当前文件内容一致，否则整次更新被拒绝。
    api_key 传 null 表示清除，base_url 与 model 传 null 会被拒绝。

    Attributes:
        version: 当前设置文件的 SHA-256 版本号。
        base_url: 新的模型接口地址。
        model: 新的模型名称。
        api_key: 新的密钥（传 null 表示显式清空）。
    """

    model_config = ConfigDict(extra="forbid")

    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    base_url: str | None = None
    model: str | None = None
    api_key: SecretStr | None = None
