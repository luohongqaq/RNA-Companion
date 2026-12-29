"""定义角色资源清单的字段、默认值与视觉选项转换。

角色包读取器负责加载文件和汇总校验错误。向导预览和正式角色渲染共享同一份清单结构。
"""

from dataclasses import dataclass, field

from contracts.character import (
    BackgroundAsset,
    CharacterVisuals,
    ExpressionAsset,
    OutfitOption,
    SpriteDisplay,
    VisualOption,
)


@dataclass(frozen=True, kw_only=True)
class BackgroundEntry:
    """一张背景：id 用于选择，name 用于展示，file 是相对角色根目录的路径。

    Attributes:
        id: 背景唯一标识，供默认选择与接口引用。
        name: 背景中文展示名称。
        file: 背景图片相对角色根目录的路径。
    """
    id: str
    name: str
    file: str

    def __post_init__(self) -> None:
        """拒绝缺少标识、展示名或图片路径的背景条目。"""
        if not self.id or not self.name or not self.file:
            raise ValueError("背景标识、名称和文件路径不能为空。")


@dataclass(frozen=True, kw_only=True)
class BackgroundCatalog:
    """背景清单；default_id 必须指向其中一张。

    模型允许 items 为空，是为了让"一张都没有"报成可解释的问题，而不是一层字段缺失；
    登记要求至少一张背景。

    Attributes:
        default_id: 默认选用的背景标识；未配置时为 None。
        items: 角色拥有的全部背景条目元组。
    """
    default_id: str | None = None
    items: tuple[BackgroundEntry, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ExpressionSelection:
    """用服装、姿势和表情三个 ID 标识一个立绘组合。

    Attributes:
        outfit_id: 服装标识。
        pose_id: 姿势标识。
        expression_id: 表情标识。
    """
    outfit_id: str
    pose_id: str
    expression_id: str


@dataclass(frozen=True, kw_only=True)
class OutfitDefinition:
    """用户可选服装及默认姿势、表情；source_code 供追溯原文件名。

    Attributes:
        name: 服装中文展示名称。
        source_code: 原始素材文件命名代码，用于追溯来源。
        default_pose_id: 该服装的默认姿势标识。
        default_expression_id: 该服装的默认表情标识。
    """
    name: str
    source_code: str
    default_pose_id: str
    default_expression_id: str


@dataclass(frozen=True, kw_only=True)
class PoseDefinition:
    """一个姿势：中文名供模型输出，描述说明实际画面，用于生成角色卡的允许列表。

    Attributes:
        name: 姿势中文名称，供模型在回复中直接输出。
        description: 画面姿态说明，用于生成角色卡允许列表。
    """
    name: str
    description: str = ""

    def __post_init__(self) -> None:
        """保证可选姿势具有供模型使用的名称。"""
        if not self.name:
            raise ValueError("姿势名称不能为空。")


@dataclass(frozen=True, kw_only=True)
class ExpressionDefinition:
    """表情的中文名、使用说明、原始代码和启用状态；禁用表情不参与匹配。

    Attributes:
        name: 表情中文名称。
        description: 表情使用场景说明。
        source_code: 原始素材文件命名代码。
        enabled: 是否启用该表情参与模型输出匹配。
    """
    name: str
    description: str = ""
    source_code: str
    enabled: bool


@dataclass(frozen=True, kw_only=True)
class ExpressionImage(ExpressionSelection):
    """实际立绘记录；继承的三个 ID 标识组合，file 是相对角色根目录的路径。

    Attributes:
        asset_id: 立绘资源唯一标识。
        file: 立绘图片相对角色根目录的路径。
        source_filename: 原始素材文件名。
        enabled: 是否启用该立绘图片。
    """
    asset_id: str
    file: str
    source_filename: str
    enabled: bool


@dataclass(frozen=True, kw_only=True)
class ExpressionFallbackPolicy:
    """清单中描述的回退顺序；实际顺序由业务服务执行。

    Attributes:
        description: 回退策略说明文本。
        order: 按优先级排列的回退维度键元组。
    """
    description: str
    order: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class ExpressionCatalog:
    """立绘配置，包括名称映射、默认组合和实际存在的图片。

    Attributes:
        filename_template: 立绘文件名解析/匹配模板。
        default: 默认服装、姿势与表情组合。
        outfits: 服装标识到服装定义的映射。
        poses: 姿势标识到姿势定义的映射。
        expressions: 表情标识到表情定义的映射。
        fallback_policy: 立绘缺失时的回退策略说明。
        assets: 角色目录下登记的全部立绘图片元组。
    """
    filename_template: str
    default: ExpressionSelection
    outfits: dict[str, OutfitDefinition]
    poses: dict[str, PoseDefinition]
    expressions: dict[str, ExpressionDefinition]
    fallback_policy: ExpressionFallbackPolicy
    assets: tuple[ExpressionImage, ...]

    def available_pose_items(self) -> tuple[tuple[str, PoseDefinition], ...]:
        """列出至少有一张启用立绘的姿势，带它们的标识。

        Returns:
            按清单顺序排列的 (标识, 姿势定义)。
        """
        pose_ids = {asset.pose_id for asset in self.assets if asset.enabled}
        return tuple((pose_id, pose) for pose_id, pose in self.poses.items() if pose_id in pose_ids)

    def available_expression_items(self) -> tuple[tuple[str, ExpressionDefinition], ...]:
        """列出已启用的表情，带它们的标识。

        Returns:
            按清单顺序排列的 (标识, 表情定义)。
        """
        return tuple(
            (expression_id, expression)
            for expression_id, expression in self.expressions.items()
            if expression.enabled
        )

    def available_poses(self) -> tuple[PoseDefinition, ...]:
        """列出至少有一张启用立绘的姿势。

        Returns:
            按清单顺序排列的姿势定义。
        """
        return tuple(pose for _, pose in self.available_pose_items())

    def available_expressions(self) -> tuple[ExpressionDefinition, ...]:
        """列出已启用的表情。

        Returns:
            按清单顺序排列的表情定义。
        """
        return tuple(expression for _, expression in self.available_expression_items())


@dataclass(frozen=True, kw_only=True)
class CharacterResourceManifest:
    """角色根目录 manifest.json 的完整数据结构。

    Attributes:
        schema_version: 清单结构版本号。
        character_id: 角色唯一标识，通常与目录名一致。
        name: 角色名称；缺失时为 None 以便校验报错。
        user_appellation: 角色称呼用户的方式；缺失时为 None 以便校验报错。
        scene_recall_enabled: 是否为该角色启用场景召回能力。
        file_base: 角色资源文件的基准路径。
        backgrounds: 背景目录配置。
        expression: 立绘目录配置；缺失时为 None 以便报出专用问题码。
    """
    schema_version: int
    character_id: str
    name: str | None = None
    # 称呼必填；模型允许 None 只是为了让"没写"报成专用问题码，而不是一层字段缺失。
    user_appellation: str | None = None
    scene_recall_enabled: bool = False
    file_base: str
    backgrounds: BackgroundCatalog = field(default_factory=BackgroundCatalog)
    # 省略 expression 时校验会报"没有立绘"，而不是让缺字段变成一句含糊的 schema 错误。
    expression: ExpressionCatalog | None = None
    # 可选的立绘显示标定参数，缺省时前端完全沿用自动可见框对齐。
    display: SpriteDisplay = field(default_factory=SpriteDisplay)


    def to_visuals(self) -> CharacterVisuals:
        """从已校验的清单派生视觉选项。"""
        catalog = self.expression
        return CharacterVisuals(
            default_background_id=self.backgrounds.default_id or "",
            backgrounds=tuple(
                BackgroundAsset(item.id, item.name, item.file)
                for item in self.backgrounds.items
            ),
            poses=tuple(
                # 名字统一去掉首尾空格：清单校验按去空格后的名字查重，模型输出也按它匹配。
                VisualOption(pose_id, pose.name.strip(), pose.description)
                for pose_id, pose in catalog.available_pose_items()
            ),
            expressions=tuple(
                VisualOption(expression_id, item.name.strip(), item.description)
                for expression_id, item in catalog.available_expression_items()
            ),
            outfits=tuple(
                OutfitOption(
                    outfit_id, outfit.name, outfit.default_pose_id, outfit.default_expression_id
                )
                for outfit_id, outfit in catalog.outfits.items()
            ),
            default_outfit_id=catalog.default.outfit_id,
            default_pose_id=catalog.default.pose_id,
            default_expression_id=catalog.default.expression_id,
            assets=tuple(
                ExpressionAsset(
                    item.asset_id, item.outfit_id, item.pose_id, item.expression_id, item.file
                )
                for item in catalog.assets
                if item.enabled
            ),
            display=self.display,
        )
