"""定义用户设置和模型连接测试的 HTTP 请求与响应。

请求保留密钥字段是否出现的信息，由连接设置决定是否继承旧值。
响应只公开密钥配置状态，供桌面设置页显示。
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from contracts.settings import UNSET, ModelBinding, ProviderSettings, VectorConnectionSettings
from shared.errors import InvalidInputError


ProviderId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
SettingValue = int | float | bool | str | None


class ProviderSettingsRequest(BaseModel):
    """单个模型厂商设置：地址和密钥只保存一份。"""

    model_config = ConfigDict(extra="forbid")
    name: str
    base_url: str
    api_key: SecretStr | None = None

    def to_settings(self, previous: ProviderSettings | None) -> ProviderSettings:
        """将未提交、显式清空和填写密钥分别转换为业务输入。"""
        key = UNSET
        if self.api_key is not None:
            key = self.api_key.get_secret_value()
        elif "api_key" in self.model_fields_set:
            key = None
        return ProviderSettings.from_update(
            name=self.name, base_url=self.base_url, api_key=key, previous=previous,
        )


class ProviderTestRequest(ProviderSettingsRequest):
    """厂商连通测试请求：额外携带一次性的测试模型名，不持久化到厂商定义。"""

    model: str


class ModelBindingRequest(BaseModel):
    """某个功能用途选择的厂商与模型名称。"""

    model_config = ConfigDict(extra="forbid")
    provider_id: ProviderId
    model: str

    def to_binding(self) -> ModelBinding:
        """转换为内部模型绑定对象并执行校验。"""
        return ModelBinding(provider_id=self.provider_id, model=self.model)


class VectorConnectionRequest(BaseModel):
    """向量化与重排共用的地址和密钥，禁止覆盖模型和维度。"""

    model_config = ConfigDict(extra="forbid")
    base_url: str
    api_key: SecretStr | None = None

    def to_settings(self, previous: VectorConnectionSettings | None) -> VectorConnectionSettings:
        """地址不变才允许留空沿用已保存的密钥，禁止将环境密钥复制到覆盖值。"""
        key = self.api_key.get_secret_value().strip() if self.api_key else ""
        address = self.base_url.strip()
        if key:
            return VectorConnectionSettings(address, key)
        if previous and previous.base_url == address:
            return previous
        raise InvalidInputError("请填写 Qwen 密钥，修改服务地址时需重新填写")


class VectorSettingsUpdateRequest(BaseModel):
    """缺省使用已保存配置，显式 null 使用启动配置。"""

    model_config = ConfigDict(extra="forbid")
    version: str
    vector: VectorConnectionRequest | None = None

    def resolve_vector(self, previous: VectorConnectionSettings | None) -> VectorConnectionSettings | None:
        """保留旧客户端省略的配置，显式清除时恢复启动配置。"""
        if "vector" not in self.model_fields_set:
            return previous
        return self.vector.to_settings(previous) if self.vector else None


class UserSettingsUpdateRequest(VectorSettingsUpdateRequest):
    """按文件版本整体提交，省略的参数覆盖项恢复为启动配置。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    providers: dict[ProviderId, ProviderSettingsRequest]
    assignments: dict[str, ModelBindingRequest]
    voice_key: SecretStr | None = None
    values: dict[str, SettingValue]


class ProviderSettingsResponse(BaseModel):
    """公开厂商信息和密钥配置状态。"""

    name: str
    base_url: str
    configured: bool


class ModelBindingResponse(BaseModel):
    """公开某用途绑定的厂商与模型名称。"""

    provider_id: str
    model: str


class ModelStatisticsResponse(BaseModel):
    """设置页展示的模型调用计数、耗时和 Token 用量。"""

    model: str
    count: int
    failed: int
    timeouts: int
    average: float
    input_tokens: int = 0
    output_tokens: int = 0
    cache_hit_tokens: int = 0
    total_tokens: int = 0


class VectorConnectionResponse(BaseModel):
    """仅返回连接来源和只读模型信息。"""

    base_url: str
    configured: bool
    overridden: bool
    embedding_model: str
    dimension: int
    rerank_model: str


class UserSettingsResponse(BaseModel):
    """已保存的用户设置、默认值和运行时应用状态。"""

    version: str
    providers: dict[str, ProviderSettingsResponse]
    defaults: dict[str, SettingValue]
    assignments: dict[str, ModelBindingResponse]
    values: dict[str, SettingValue]
    models: dict[str, str]
    restart_fields: list[str]
    voice_key_configured: bool
    voice_key_override: bool
    applying: bool
    error: str
    memory_status: str
    vector: VectorConnectionResponse
    capabilities: dict[str, str]
    chat_enabled: bool
    statistics: list[ModelStatisticsResponse]


class ModelConnectionTestResponse(BaseModel):
    """模型连接测试的实际耗时。"""

    seconds: float
