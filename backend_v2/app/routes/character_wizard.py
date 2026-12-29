"""创建角色的向导：草稿、校验、预览和提交。

路由负责草稿请求和上传协议，向导服务校验并提交角色包。
提交成功后按正式角色详情模型返回登记结果。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Response, UploadFile, status

from app.dependencies import get_character_wizard
from app.schemas.character import CharacterDetailResponse
from app.schemas.character_wizard import (
    DraftCheckResponse,
    DraftPreviewResponse,
    DraftResponse,
    UpdateDraftRequest,
)
from features.wizard import CharacterWizardService


router = APIRouter(prefix="/api/v1/character-wizard", tags=["角色向导"])
Wizard = Annotated[CharacterWizardService, Depends(get_character_wizard)]


@router.get("/schema")
def get_wizard_schema() -> dict:
    """返回向导的步骤和字段定义。

    字段的必填性、类型和长度限制都由服务给出，前端照着渲染即可。

    Returns:
        步骤列表。
    """
    return CharacterWizardService.get_schema()


@router.get("/drafts", response_model=list[DraftResponse])
async def list_drafts(wizard: Wizard) -> list[DraftResponse]:
    """列出全部草稿，最近改动的在前。

    Args:
        wizard: 向导。

    Returns:
        草稿列表。
    """
    return [DraftResponse.model_validate(draft, from_attributes=True) for draft in await wizard.list_drafts()]


@router.post("/drafts", response_model=DraftResponse, status_code=status.HTTP_201_CREATED)
async def create_draft(wizard: Wizard) -> DraftResponse:
    """新建一份空草稿。

    草稿不设过期时间：用户想留就留，想丢就删。

    Args:
        wizard: 向导。

    Returns:
        新草稿。
    """
    return DraftResponse.model_validate(await wizard.create_draft(), from_attributes=True)


@router.delete("/drafts/{draft_id}", status_code=status.HTTP_204_NO_CONTENT)
async def discard_draft(draft_id: str, wizard: Wizard) -> Response:
    """废弃一份草稿。

    Args:
        draft_id: 草稿标识。
        wizard: 向导。

    Returns:
        空响应。

    Raises:
        NotFoundError: 草稿不存在。
    """
    await wizard.discard_draft(draft_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/drafts/{draft_id}", response_model=DraftResponse)
async def get_draft(draft_id: str, wizard: Wizard) -> DraftResponse:
    """读取一份草稿。

    Args:
        draft_id: 草稿标识。
        wizard: 向导。

    Returns:
        草稿。

    Raises:
        NotFoundError: 草稿不存在。
    """
    return DraftResponse.model_validate(await wizard.get_draft(draft_id), from_attributes=True)


@router.patch("/drafts/{draft_id}", response_model=DraftResponse)
async def update_draft(draft_id: str, payload: UpdateDraftRequest, wizard: Wizard) -> DraftResponse:
    """更新草稿里允许改的字段。

    只提交要改的字段，没提交的保持原样。角色卡、提示词和清单在校验、预览和提交时按草稿现拼，
    提交之前不写进角色包。

    Args:
        draft_id: 草稿标识。
        payload: 要改的字段。
        wizard: 向导。

    Returns:
        更新后的草稿。

    Raises:
        NotFoundError: 草稿不存在。
        InvalidInputError: 提交了不允许改的字段。
    """
    patch = payload.model_dump(exclude_unset=True, exclude_none=True)
    return DraftResponse.model_validate(await wizard.update_draft(draft_id, patch), from_attributes=True)


@router.post("/drafts/{draft_id}/assets", response_model=DraftResponse)
async def upload_asset(
    draft_id: str,
    wizard: Wizard,
    kind: Annotated[str, Form()],
    file: UploadFile,
    name: Annotated[str | None, Form()] = None,
    pose_id: Annotated[str | None, Form()] = None,
) -> DraftResponse:
    """给草稿加一张背景或立绘。

    只收 PNG；立绘的 `name` 是模型选表情时用的名字，不给就用文件名。

    Args:
        draft_id: 草稿标识。
        wizard: 向导。
        kind: background 或 expression。
        file: 图片文件。
        name: 展示名。
        pose_id: 立绘所属姿势，背景省略。

    Returns:
        更新后的草稿。

    Raises:
        NotFoundError: 草稿不存在。
        InvalidInputError: 类别不对、不是 PNG 或太大。
    """
    draft = await wizard.add_asset(draft_id, kind, name, file.filename or "", file.read, pose_id)
    return DraftResponse.model_validate(draft, from_attributes=True)


@router.get("/drafts/{draft_id}/assets/{asset_id}")
async def get_draft_asset(draft_id: str, asset_id: str, wizard: Wizard) -> Response:
    """读取草稿里的一张图。

    Args:
        draft_id: 草稿标识。
        asset_id: 图片标识。
        wizard: 向导。

    Returns:
        PNG 字节。

    Raises:
        NotFoundError: 草稿或图片不存在。
    """
    return Response(content=await wizard.read_asset(draft_id, asset_id), media_type="image/png")


@router.delete("/drafts/{draft_id}/assets/{asset_id}", response_model=DraftResponse)
async def delete_asset(draft_id: str, asset_id: str, wizard: Wizard) -> DraftResponse:
    """删掉草稿里的一张图。

    Args:
        draft_id: 草稿标识。
        asset_id: 图片标识。
        wizard: 向导。

    Returns:
        更新后的草稿。

    Raises:
        NotFoundError: 草稿或图片不存在。
    """
    return DraftResponse.model_validate(await wizard.remove_asset(draft_id, asset_id), from_attributes=True)


@router.post("/drafts/{draft_id}/check", response_model=DraftCheckResponse)
async def check_draft(draft_id: str, wizard: Wizard) -> DraftCheckResponse:
    """校验草稿。

    每条问题都带 `step`，界面据此把用户带回出问题的那一步；`ok` 为假时不能提交。

    Args:
        draft_id: 草稿标识。
        wizard: 向导。

    Returns:
        校验结果。

    Raises:
        NotFoundError: 草稿不存在。
    """
    return DraftCheckResponse.model_validate(await wizard.check_draft(draft_id), from_attributes=True)


@router.get("/drafts/{draft_id}/preview", response_model=DraftPreviewResponse)
async def preview_draft(draft_id: str, wizard: Wizard) -> DraftPreviewResponse:
    """预览草稿当前的样子。

    角色卡已渲染（称呼替换、列表按清单重建），系统提示词末尾已经追加了输出契约——
    这就是模型将来实际读到的东西。

    Args:
        draft_id: 草稿标识。
        wizard: 向导。

    Returns:
        渲染后的卡、提示词与选项名。

    Raises:
        NotFoundError: 草稿不存在。
        InvalidInputError: 角色卡里有未替换的模板变量。
    """
    preview = await wizard.preview_draft(draft_id)
    return DraftPreviewResponse(
        card=preview.card,
        system_prompt=preview.system_prompt,
        poses=[option.name for option in preview.visuals.poses],
        expressions=[option.name for option in preview.visuals.expressions],
        backgrounds=[item.name for item in preview.visuals.backgrounds],
    )


@router.post("/drafts/{draft_id}/commit", response_model=CharacterDetailResponse, status_code=status.HTTP_201_CREATED)
async def commit_draft(draft_id: str, wizard: Wizard) -> CharacterDetailResponse:
    """把草稿提交成正式角色。

    提交前会全量校验；通过后目录挪进角色根目录、登记进库，草稿随即消失。
    新角色马上可以开对话。

    Args:
        draft_id: 草稿标识。
        wizard: 向导。

    Returns:
        新建的角色。

    Raises:
        NotFoundError: 草稿不存在。
        InvalidInputError: 还有阻断问题，或角色名已被占用。
    """
    return CharacterDetailResponse.model_validate(await wizard.commit_draft(draft_id), from_attributes=True)
