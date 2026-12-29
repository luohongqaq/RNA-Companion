"""定义创建角色向导的表单、草稿、校验契约。

向导服务提供步骤说明并接受局部修改，草稿记录包含已上传的素材引用。
草稿存档由向导管理，正式角色和预览结果由角色模块提供。
"""

from dataclasses import dataclass, field
from typing import NotRequired, TypedDict


class WizardField(TypedDict):
    """一个表单字段，只有适用时才提供长度上限、提示或默认值。

    Attributes:
        key: 字段键名。
        label: 界面展示的中文标签。
        type: 表单输入控件类型。
        required: 是否为必填字段。
        max_length: 文本最大长度限制；不限制时省略。
        hint: 给用户填写的提示文案；无提示时省略。
        default: 字段默认值；无默认值时省略。
    """

    key: str
    label: str
    type: str
    required: bool
    max_length: NotRequired[int]
    hint: NotRequired[str]
    default: NotRequired[str]


class WizardStep(TypedDict):
    """按界面顺序展示的一步及其字段。

    Attributes:
        id: 步骤唯一标识。
        title: 步骤展示标题。
        fields: 该步骤包含的表单字段列表。
    """

    id: str
    title: str
    fields: list[WizardField]


class WizardSchema(TypedDict):
    """向导提供给客户端的表单定义。

    Attributes:
        steps: 按界面顺序排列向导步骤列表。
    """

    steps: list[WizardStep]


class DraftPatch(TypedDict, total=False):
    """只包含本次修改的字段，sections 按章节合并。

    Attributes:
        name: 更新后的角色名。
        user_appellation: 更新后的用户称呼。
        sections: 需合并更新的角色卡章节内容，键为节标题。
        extra: 更新后的补充设定正文。
        system_prompt: 更新后的系统提示词正文。
        poses: 完整姿势名称表。
        outfits: 服装标识与名称。
        pose_outfits: 姿势所属的服装标识。
        asset_names: 图片标识与新名称。
    """

    name: str
    user_appellation: str
    sections: dict[str, str]
    extra: str
    system_prompt: str
    poses: dict[str, str]
    outfits: dict[str, str]
    pose_outfits: dict[str, str]
    asset_names: dict[str, str]


@dataclass(frozen=True)
class DraftAsset:
    """草稿里的一张图。

    Attributes:
        asset_id: 图片标识，也是立绘在清单里的组合标识。
        name: 展示名；立绘的名字是模型选表情时用的。
        file: 相对角色根目录的路径。
        pose_id: 立绘所属姿势，背景为 None。
    """

    asset_id: str
    name: str
    file: str
    pose_id: str | None = None


@dataclass(frozen=True)
class CharacterDraft:
    """一份角色草稿。

    Attributes:
        draft_id: 草稿标识。
        name: 角色名。
        user_appellation: 角色怎么称呼用户。
        sections: 六节正文，键是节标题。
        extra: 附加在六节后面的补充设定。
        system_prompt: 用户写的系统提示词。
        backgrounds: 背景图。
        expressions: 每张立绘对应一个姿势与表情组合。
        poses: 姿势标识和名称，允许暂存没有图片的姿势。
        outfits: 服装标识与名称，首套为默认服装。
        pose_outfits: 姿势所属的服装标识。
        created_at: 创建时间。
        updated_at: 最后修改时间。
    """

    draft_id: str
    name: str
    user_appellation: str
    sections: dict[str, str]
    extra: str
    system_prompt: str
    backgrounds: tuple[DraftAsset, ...]
    expressions: tuple[DraftAsset, ...]
    created_at: str
    updated_at: str
    poses: dict[str, str] = field(default_factory=lambda: {"standing": "正面自然站姿"})
    outfits: dict[str, str] = field(default_factory=lambda: {"default": "默认"})
    pose_outfits: dict[str, str] = field(default_factory=lambda: {"standing": "default"})


@dataclass(frozen=True)
class DraftIssue:
    """草稿校验发现的一个问题，带上它属于哪一步。

    Attributes:
        step: 该去哪一步改：basic、card、extra、prompt、images、review。
        code: 稳定的问题码。
        level: error 阻断提交，warning 只提示。
        target: 出问题的文件或字段。
        message: 给用户看的一句话。
        hint: 怎么改。
    """

    step: str
    code: str
    level: str
    target: str
    message: str
    hint: str = ""


@dataclass(frozen=True)
class DraftCheck:
    """草稿的全部问题，警告不会阻止提交。

    Attributes:
        issues: 校验发现的全部错误与警告元组。
    """

    issues: tuple[DraftIssue, ...]

    @property
    def ok(self) -> bool:
        """判断是否没有阻断性错误。"""
        return not any(issue.level == "error" for issue in self.issues)


__all__ = [
    "CharacterDraft", "DraftAsset", "DraftCheck", "DraftIssue", "DraftPatch",
    "WizardField", "WizardSchema", "WizardStep",
]
