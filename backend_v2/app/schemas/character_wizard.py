"""定义创建角色向导的 HTTP 请求与响应。

草稿保留姿势和图片的关联，正式清单由向导组装和校验。
"""

from pydantic import BaseModel, ConfigDict, Field


class DraftAssetResponse(BaseModel):
    """草稿里的一张图。

    Attributes:
        asset_id: 图片标识，也是立绘组合标识。
        name: 图片展示名称。
        file: 相对角色根目录的文件路径。
        pose_id: 立绘所属姿势，背景为 None。
    """

    asset_id: str
    name: str
    file: str
    pose_id: str | None = None


class DraftResponse(BaseModel):
    """一份草稿。

    Attributes:
        draft_id: 草稿唯一标识。
        name: 角色名称。
        user_appellation: 角色称呼用户的方式。
        sections: 六节角色卡正文，键为节标题。
        extra: 附加在六节后的补充设定。
        system_prompt: 用户编写的系统提示词。
        backgrounds: 已上传的背景图列表。
        expressions: 已上传的立绘表情图列表。
        poses: 姿势标识到名称的映射。
        outfits: 服装标识与名称。
        pose_outfits: 姿势所属的服装标识。
        created_at: 草稿创建时间字符串。
        updated_at: 草稿最后修改时间字符串。
    """

    draft_id: str
    name: str
    user_appellation: str
    sections: dict[str, str]
    extra: str
    system_prompt: str
    backgrounds: list[DraftAssetResponse]
    expressions: list[DraftAssetResponse]
    poses: dict[str, str]
    outfits: dict[str, str]
    pose_outfits: dict[str, str]
    created_at: str
    updated_at: str


class UpdateDraftRequest(BaseModel):
    """改草稿：只传要改的字段，没传的保持原样。

    Attributes:
        name: 新的角色名称。
        user_appellation: 新的用户称呼。
        sections: 需合并更新的角色卡章节字典。
        extra: 新的补充设定正文。
        system_prompt: 新的系统提示词正文。
        poses: 完整姿势表，不能移除仍有图片的姿势。
        outfits: 服装标识与名称，首套为默认服装。
        pose_outfits: 姿势所属的服装标识。
        asset_names: 图片标识到新名称的映射，未指定的图片保留原名。
    """

    model_config = ConfigDict(extra="forbid")

    # 上限和向导 schema 里给前端的一致，前端拦一次、这里再拦一次（boundary 校验）。
    name: str | None = Field(default=None, max_length=40)
    user_appellation: str | None = Field(default=None, max_length=20)
    sections: dict[str, str] | None = None
    extra: str | None = None
    system_prompt: str | None = None
    poses: dict[str, str] | None = None
    outfits: dict[str, str] | None = None
    pose_outfits: dict[str, str] | None = None
    asset_names: dict[str, str] | None = None


class DraftIssueResponse(BaseModel):
    """草稿校验发现的一个问题，带它属于哪一步。

    Attributes:
        step: 该问题对应的向导步骤名。
        code: 稳定的问题码。
        level: 严重程度（error 阻断提交，warning 仅提示）。
        target: 出问题的文件或字段名。
        message: 面向用户的错误说明。
        hint: 修复建议提示。
    """

    step: str
    code: str
    level: str
    target: str
    message: str
    hint: str


class DraftCheckResponse(BaseModel):
    """一次草稿校验的结果。

    Attributes:
        ok: 是否不存在阻断提交的错误。
        issues: 校验发现的全部错误与警告列表。
    """

    ok: bool
    issues: list[DraftIssueResponse]


class DraftPreviewResponse(BaseModel):
    """草稿当前样子的预览。

    Attributes:
        card: 渲染后的角色卡预览正文。
        system_prompt: 渲染后的系统提示词预览正文。
        poses: 识别出的可用姿势名称列表。
        expressions: 识别出的可用表情名称列表。
        backgrounds: 识别出的可用背景名称列表。
    """

    card: str
    system_prompt: str
    poses: list[str]
    expressions: list[str]
    backgrounds: list[str]
