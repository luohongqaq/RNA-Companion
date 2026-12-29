"""定义角色列表、详情、配置与资源读取的 HTTP 请求和响应。

列表只选取标识、角色名和称呼，详情还包含角色目录相对路径。
图片响应只提供可访问的 URL，路径转换由角色路由负责。
"""

from pydantic import BaseModel, ConfigDict, Field


class CharacterSummaryResponse(BaseModel):
    """列表里的一个角色。

    Attributes:
        character_id: 角色唯一标识。
        name: 角色展示名称。
        user_appellation: 角色称呼用户的方式。
    """

    character_id: str
    name: str
    user_appellation: str


class CharacterListResponse(BaseModel):
    """角色列表，按最近聊天排序。

    Attributes:
        items: 角色摘要列表。
    """

    items: list[CharacterSummaryResponse]


class CharacterDetailResponse(BaseModel):
    """一个角色。

    Attributes:
        character_id: 角色唯一标识。
        name: 角色展示名称。
        user_appellation: 角色称呼用户的方式。
        resource_path: 角色目录相对角色根目录的路径。
    """

    character_id: str
    name: str
    user_appellation: str
    resource_path: str


class CharacterConfigView(BaseModel):
    """角色的全部可编辑配置：清单、角色卡、系统提示词。

    Attributes:
        manifest: 角色资源清单 JSON 字典。
        card: 角色卡正文。
        system_prompt: 系统提示词正文。
    """

    manifest: dict
    card: str
    system_prompt: str


class CharacterConfigResponse(BaseModel):
    """一个角色的配置。

    Attributes:
        character_id: 角色唯一标识。
        config: 角色全部可编辑配置内容。
    """

    character_id: str
    config: CharacterConfigView


class UpdateCharacterConfigRequest(BaseModel):
    """改配置：三份完整提交，缺一份都不行。

    Attributes:
        config: 完整的新角色配置对象。
    """

    model_config = ConfigDict(extra="forbid")

    config: CharacterConfigView


class CharacterCardResponse(BaseModel):
    """角色卡原文。

    Attributes:
        character_id: 角色唯一标识。
        content: 角色卡原始正文。
    """

    character_id: str
    content: str


class CharacterPromptResponse(BaseModel):
    """一份提示词原文。

    Attributes:
        character_id: 角色唯一标识。
        kind: 提示词种类标识。
        content: 提示词原始正文。
    """

    character_id: str
    kind: str
    content: str


class BackgroundAssetResponse(BaseModel):
    """一张背景。

    Attributes:
        background_id: 背景唯一标识。
        name: 背景展示名称。
        url: 前端可访问的背景图片 URL。
    """

    background_id: str
    name: str
    url: str


class VisualOptionResponse(BaseModel):
    """一个可选姿势或表情。

    Attributes:
        option_id: 选项唯一标识。
        name: 选项中文名称。
        description: 选项画面或使用场景说明。
    """

    option_id: str
    name: str
    description: str


class OutfitOptionResponse(BaseModel):
    """一套服装及其默认姿势、表情。

    Attributes:
        outfit_id: 服装唯一标识。
        name: 服装中文展示名称。
        default_pose_id: 该服装的默认姿势标识。
        default_expression_id: 该服装的默认表情标识。
    """

    outfit_id: str
    name: str
    default_pose_id: str
    default_expression_id: str


class ExpressionAssetResponse(BaseModel):
    """一张可用的立绘。

    Attributes:
        asset_id: 立绘资源唯一标识。
        outfit_id: 所属服装标识。
        pose_id: 所属姿势标识。
        expression_id: 所属表情标识。
        url: 前端可访问的立绘图片 URL。
    """

    asset_id: str
    outfit_id: str
    pose_id: str
    expression_id: str
    url: str


class SpriteDisplayResponse(BaseModel):
    """立绘显示标定参数。

    Attributes:
        scale: 缩放倍率，1.0 表示沿用自动计算的高度。
        offset_y: 垂直偏移百分比，正数向下，负数向上。
    """

    scale: float = 1.0
    offset_y: float = 0.0


class CharacterAssetsResponse(BaseModel):
    """一个角色能用的视觉选项。

    Attributes:
        default_background_id: 默认背景标识。
        backgrounds: 可选背景图片列表。
        poses: 可选姿势列表。
        expressions: 可选表情列表。
        outfits: 可选服装列表。
        default_outfit_id: 默认服装标识。
        default_pose_id: 默认姿势标识。
        default_expression_id: 默认表情标识。
        assets: 全部可用的立绘图片列表。
        display: 立绘显示标定参数。
    """

    default_background_id: str
    backgrounds: list[BackgroundAssetResponse]
    poses: list[VisualOptionResponse]
    expressions: list[VisualOptionResponse]
    outfits: list[OutfitOptionResponse]
    default_outfit_id: str
    default_pose_id: str
    default_expression_id: str
    assets: list[ExpressionAssetResponse]
    display: SpriteDisplayResponse = Field(default_factory=SpriteDisplayResponse)
    avatar_url: str | None = None
