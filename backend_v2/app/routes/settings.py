"""模型连接设置的读写路由。

路由使用设置模块公开的模型用途校验路径参数，将请求交给设置服务处理。
配置保存和密钥处理由设置模块负责，路由只返回响应模型声明的字段。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Response

from app.dependencies import get_settings_service
from app.schemas.settings import ModelSettingsResponse, ModelSettingsUpdateRequest
from features.settings import SettingsService
from contracts.settings import ModelPurpose, ModelSettingsUpdate, SettingsView
from infrastructure.logging import LogStage


router = APIRouter(prefix="/api/v1/model-settings", tags=["模型设置"])
Service = Annotated[SettingsService, Depends(get_settings_service)]


@LogStage("settings.get")
def read_view(service: SettingsService, purpose: ModelPurpose) -> SettingsView:
    """读一次设置视图，并在请求链路上记成一个节点。

    Args:
        service: 模型设置服务。
        purpose: 模型用途，取值为 reply 或 default。

    Returns:
        设置页的只读视图。
    """
    return service.get(purpose)


@router.get("/{purpose}", response_model=ModelSettingsResponse)
async def read_model_settings(purpose: ModelPurpose, response: Response, service: Service) -> ModelSettingsResponse:
    """读取指定用途的模型设置及当前生效值。

    Args:
        purpose: 模型用途，取值为 reply 或 default。
        response: 用于写入禁止缓存的响应头。
        service: 模型设置服务。

    Returns:
        保存值、生效值、覆盖标记和重启提示；不返回密钥正文。
    """
    response.headers["Cache-Control"] = "no-store"
    return ModelSettingsResponse.model_validate(read_view(service, purpose), from_attributes=True)


@router.patch("/{purpose}", response_model=ModelSettingsResponse)
async def update_model_settings(
    purpose: ModelPurpose, payload: ModelSettingsUpdateRequest, response: Response, service: Service,
) -> ModelSettingsResponse:
    """按提交的版本更新指定用途的模型设置。

    Args:
        purpose: 模型用途，取值为 reply 或 default。
        payload: 只包含要改的字段；未出现的字段保持原值。
        response: 用于写入禁止缓存的响应头。
        service: 模型设置服务。

    Returns:
        更新后的只读视图。

    Raises:
        InvalidInputError: 字段取值非法，或清空了地址和模型名。
        InvalidStateError: 版本与文件当前内容不一致。
    """
    # 只排除未提交的字段。显式 null 必须保留，密钥在 Python 模式下仍是 SecretStr。
    fields = payload.model_dump(exclude_unset=True)
    if payload.api_key is not None:
        fields["api_key"] = payload.api_key.get_secret_value()
    view = await service.update(purpose, ModelSettingsUpdate(**fields))
    response.headers["Cache-Control"] = "no-store"
    return ModelSettingsResponse.model_validate(view, from_attributes=True)
