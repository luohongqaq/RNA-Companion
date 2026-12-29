"""定义从角色清单读取的视觉选项与图片资源。

回复组装器读取可用姿势与表情，应用层把图片相对路径转成访问地址。
是否启用及默认组合的校验由角色资源模块负责。
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BackgroundAsset:
    """一张背景。

    Attributes:
        background_id: 清单里的背景标识。
        name: 展示名。
        file: 相对角色根目录的路径。
    """

    background_id: str
    name: str
    file: str


@dataclass(frozen=True)
class VisualOption:
    """模型可选的姿势或表情。

    Attributes:
        option_id: 清单里的标识。
        name: 中文名，模型输出的就是它。
        description: 画面说明，写进卡片的允许列表。
    """

    option_id: str
    name: str
    description: str


@dataclass(frozen=True)
class OutfitOption:
    """一套服装及其默认姿势、表情。

    Attributes:
        outfit_id: 服装标识。
        name: 展示名。
        default_pose_id: 这套服装的默认姿势。
        default_expression_id: 这套服装的默认表情。
    """

    outfit_id: str
    name: str
    default_pose_id: str
    default_expression_id: str


@dataclass(frozen=True)
class ExpressionAsset:
    """一张可用的立绘。

    Attributes:
        asset_id: 立绘标识。
        outfit_id: 所属服装。
        pose_id: 姿势。
        expression_id: 表情。
        file: 相对角色根目录的路径。
    """

    asset_id: str
    outfit_id: str
    pose_id: str
    expression_id: str
    file: str


@dataclass(frozen=True)
class SpriteDisplay:
    """立绘显示标定参数，供前端在自动对齐基础上微调大小与上下位置。

    Attributes:
        scale: 缩放倍率，1.0 表示沿用自动计算的高度。
        offset_y: 垂直偏移百分比，正数向下，负数向上。
    """

    scale: float = 1.0
    offset_y: float = 0.0

    def __post_init__(self) -> None:
        """校验标定参数处于合理范围，避免前端渲染异常。"""
        if not 0.3 <= self.scale <= 3.0:
            raise ValueError("立绘缩放倍率必须在 0.3 到 3.0 之间。")
        if not -60.0 <= self.offset_y <= 60.0:
            raise ValueError("立绘垂直偏移必须在 -60 到 60 之间。")


@dataclass(frozen=True)
class CharacterVisuals:
    """一个角色能用的视觉选项，全部来自清单。

    Attributes:
        default_background_id: 默认背景。
        backgrounds: 全部背景。
        poses: 至少有一张启用立绘的姿势。
        expressions: 已启用的表情。
        outfits: 全部服装。
        default_outfit_id: 全角默认服装。
        default_pose_id: 全角默认姿势。
        default_expression_id: 全角默认表情。
        assets: 已启用的立绘。
        display: 立绘显示标定参数。
    """

    default_background_id: str
    backgrounds: tuple[BackgroundAsset, ...]
    poses: tuple[VisualOption, ...]
    expressions: tuple[VisualOption, ...]
    outfits: tuple[OutfitOption, ...]
    default_outfit_id: str
    default_pose_id: str
    default_expression_id: str
    assets: tuple[ExpressionAsset, ...]
    display: SpriteDisplay = field(default_factory=SpriteDisplay)
