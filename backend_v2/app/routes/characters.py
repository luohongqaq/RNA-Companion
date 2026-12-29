"""角色登记、配置与资源读取。

路由将编辑内容组装为完整配置，按列表或详情模型筛选业务结果。
角色服务返回资源相对路径，路由负责 URL 编码和图片响应。
"""

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Response, UploadFile

from app.dependencies import get_character_service
from infrastructure.llm.chat_client import model_statistics
from app.schemas.character import (
    BackgroundAssetResponse,
    ExpressionAssetResponse,
    CharacterAssetsResponse,
    CharacterCardResponse,
    CharacterConfigResponse,
    CharacterDetailResponse,
    CharacterListResponse,
    CharacterPromptResponse,
    UpdateCharacterConfigRequest,
)
from contracts.character import AssetKind, CharacterConfig, MAX_IMAGE_BYTES, PromptKind
from features.character import CharacterService


CHARACTER_PREFIX = "/api/v1/characters"
router = APIRouter(prefix=CHARACTER_PREFIX, tags=["角色管理"])
Service = Annotated[CharacterService, Depends(get_character_service)]


def _asset_url(character_id: str, kind: str, file: str) -> str:
    """拼一张图片的访问路径。

    清单里存的是相对角色根目录的路径，URL 里保留子目录（立绘按服装/姿势/表情分层）。

    Args:
        character_id: 角色标识。
        kind: background 或 expression。
        file: 清单里的相对路径。

    Returns:
        以 / 开头的访问路径。
    """

    prefix = f"{kind}/"
    # 清单里的路径可能带子目录前缀（background/…），URL 里已经有一个，去掉重复的那段。
    relative = file[len(prefix):] if file.startswith(prefix) else file
    # 子目录和文件名里可能有空格或中文，拼进 URL 要按路径段编码。
    encoded = "/".join(quote(part) for part in relative.split("/"))
    return f"{CHARACTER_PREFIX}/{character_id}/assets/{kind}/{encoded}"


@router.get("", response_model=CharacterListResponse)
async def list_characters(service: Service) -> CharacterListResponse:
    """列出登记过的角色，按最近聊天排序。

    聊过天的按最后一条消息时间从新到旧；没聊过天的排在后面，同类按标识升序。
    顺序由服务端固定，前端不需要再排。

    Args:
        service: 角色服务。

    Returns:
        角色列表。
    """
    characters = await service.list_characters()
    return CharacterListResponse.model_validate({"items": characters}, from_attributes=True)


@router.get("/{character_id}", response_model=CharacterDetailResponse)
async def get_character(character_id: str, service: Service) -> CharacterDetailResponse:
    """读取角色详情。

    Args:
        character_id: 角色标识。
        service: 角色服务。

    Returns:
        角色详情。

    Raises:
        NotFoundError: 角色不存在。
    """
    return CharacterDetailResponse.model_validate(await service.get_character(character_id), from_attributes=True)


@router.get("/{character_id}/usage")
async def get_character_usage(character_id: str, service: Service) -> dict[str, list[dict]]:
    """按模型返回该角色累计的调用次数与 token 用量。"""
    await service.get_character(character_id)
    return {"items": model_statistics(character_id=character_id)}


@router.get("/{character_id}/config", response_model=CharacterConfigResponse)
async def get_character_config(character_id: str, service: Service) -> CharacterConfigResponse:
    """读取角色的清单原文。

    Args:
        character_id: 角色标识。
        service: 角色服务。

    Returns:
        清单 JSON。

    Raises:
        NotFoundError: 角色或清单不存在。
        InvalidStateError: 清单读不出来或不是合法 JSON。
    """
    config = await service.get_config(character_id)
    return CharacterConfigResponse.model_validate(
        {"character_id": character_id, "config": config}, from_attributes=True,
    )


@router.put("/{character_id}/config", response_model=CharacterConfigResponse)
async def update_character_config(
    character_id: str, payload: UpdateCharacterConfigRequest, service: Service,
) -> CharacterConfigResponse:
    """改角色配置。

    提交的是**三份完整内容**：清单、角色卡、系统提示词。校验的是新状态——三份新内容
    一起参与校验，图片仍按目录里的真实文件检查；任何一项不合格返回 422，磁盘上
    什么都不动。通过后三份先写成临时文件，再逐个替换，最后同步库里的名称与称呼。

    Args:
        character_id: 角色标识。
        payload: 新的清单、角色卡和系统提示词。
        service: 角色服务。

    Returns:
        写进去的配置。

    Raises:
        NotFoundError: 角色不存在。
        InvalidInputError: 配置格式不对或没有通过校验。
        InvalidStateError: 文件写不进去。
    """
    update = CharacterConfig(**payload.config.model_dump())
    config = await service.save_config(character_id, update)
    return CharacterConfigResponse.model_validate(
        {"character_id": character_id, "config": config}, from_attributes=True,
    )


@router.get("/{character_id}/card", response_model=CharacterCardResponse)
async def get_character_card(character_id: str, service: Service) -> CharacterCardResponse:
    """读取角色卡原文。

    返回文件里的正文，`{{ user_name }}` 没有被替换——渲染后的正文见 `/card/rendered`。

    Args:
        character_id: 角色标识。
        service: 角色服务。

    Returns:
        角色卡正文。

    Raises:
        NotFoundError: 角色或角色卡不存在。
        InvalidStateError: 角色卡读不出来或不是 UTF-8。
    """
    return CharacterCardResponse(character_id=character_id, content=await service.get_card(character_id))


@router.get("/{character_id}/prompts/{kind}", response_model=CharacterPromptResponse)
async def get_character_prompt(
    character_id: str, kind: PromptKind, service: Service,
) -> CharacterPromptResponse:
    """读取一份提示词原文。

    目前只有 `system`（系统提示词）；说话风格写在角色卡的「语言指纹」一节。

    Args:
        character_id: 角色标识。
        kind: 提示词种类。
        service: 角色服务。

    Returns:
        提示词正文。

    Raises:
        NotFoundError: 角色或提示词文件不存在。
        InvalidStateError: 文件读不出来或不是 UTF-8。
    """
    content = await service.get_prompt(character_id, kind)
    return CharacterPromptResponse(character_id=character_id, kind=kind.value, content=content)


@router.get("/{character_id}/assets/{kind}/{file_path:path}")
async def get_character_asset(
    character_id: str, kind: AssetKind, file_path: str, service: Service,
) -> Response:
    """读取一张背景或立绘。

    路径是相对该类子目录的路径（例如 `default/standing/neutral.png`），必须是 png，
    解析后还要落在该子目录里，所以 URL 里的路径不能用来跳目录。

    Args:
        character_id: 角色标识。
        kind: 背景或立绘。
        file_path: 相对子目录的路径。
        service: 角色服务。

    Returns:
        PNG 字节。

    Raises:
        NotFoundError: 角色、路径或文件不存在。
        InvalidStateError: 文件读不出来。
    """
    content = await service.get_image(character_id, kind, file_path)
    return Response(content=content, media_type="image/png")


@router.get("/{character_id}/avatar")
async def get_character_avatar(character_id: str, service: Service) -> Response:
    """读取角色的自定义头像 PNG。"""
    content = await service.get_avatar(character_id)
    return Response(
        content=content,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@router.put("/{character_id}/avatar")
async def upload_character_avatar(
    character_id: str,
    service: Service,
    file: Annotated[UploadFile, File(...)],
) -> dict[str, str]:
    """上传并替换角色的自定义头像（仅限 PNG）。"""
    content = await file.read(MAX_IMAGE_BYTES + 1)
    version = await service.save_avatar(character_id, content)
    return {"avatar_url": f"{CHARACTER_PREFIX}/{character_id}/avatar?v={version}"}


@router.delete("/{character_id}/avatar", status_code=204)
async def delete_character_avatar(character_id: str, service: Service) -> Response:
    """删除角色自定义头像，恢复使用立绘自动裁剪。"""
    await service.delete_avatar(character_id)
    return Response(status_code=204)


@router.get("/{character_id}/card/rendered", response_model=CharacterCardResponse)
async def get_rendered_character_card(character_id: str, service: Service) -> CharacterCardResponse:
    """读取渲染后的角色卡。

    称呼已替换成语义上的称呼，姿势和表情的允许列表已按清单重建——这就是模型实际读到的那一份。
    编辑器要看原文时用 `/card`。

    Args:
        character_id: 角色标识。
        service: 角色服务。

    Returns:
        渲染后的角色卡正文。

    Raises:
        NotFoundError: 角色或角色卡不存在。
        InvalidStateError: 角色卡读不出来、不是 UTF-8，或渲染失败。
    """
    return CharacterCardResponse(
        character_id=character_id, content=await service.get_rendered_card(character_id)
    )


@router.get("/{character_id}/assets", response_model=CharacterAssetsResponse)
async def get_character_assets(character_id: str, service: Service) -> CharacterAssetsResponse:
    """读取角色能用的视觉选项。

    全部来自清单：背景、服装、至少有一张立绘的姿势、已启用的表情，以及已启用的立绘。
    默认项单独给出来，前端渲染第一帧不用自己推断。图片的 `url` 是站内路径，
    可以直接拼到接口根地址上。

    Args:
        character_id: 角色标识。
        service: 角色服务。

    Returns:
        视觉选项。

    Raises:
        NotFoundError: 角色不存在。
        InvalidStateError: 清单有问题。
    """
    visuals = await service.get_visuals(character_id)
    avatar_version = await service.get_avatar_version(character_id)
    avatar_url = (
        f"{CHARACTER_PREFIX}/{character_id}/avatar?v={avatar_version}"
        if avatar_version is not None
        else None
    )
    return CharacterAssetsResponse.model_validate(
        {
            "default_background_id": visuals.default_background_id,
            "default_outfit_id": visuals.default_outfit_id,
            "default_pose_id": visuals.default_pose_id,
            "default_expression_id": visuals.default_expression_id,
            "poses": visuals.poses,
            "expressions": visuals.expressions,
            "outfits": visuals.outfits,
            "backgrounds": [
                BackgroundAssetResponse(
                    background_id=item.background_id,
                    name=item.name,
                    url=_asset_url(character_id, AssetKind.BACKGROUND, item.file),
                )
                for item in visuals.backgrounds
            ],
            "assets": [
                ExpressionAssetResponse(
                    asset_id=item.asset_id,
                    outfit_id=item.outfit_id,
                    pose_id=item.pose_id,
                    expression_id=item.expression_id,
                    url=_asset_url(character_id, AssetKind.EXPRESSION, item.file),
                )
                for item in visuals.assets
            ],
            "display": visuals.display,
            "avatar_url": avatar_url,
        },
        from_attributes=True,
    )
