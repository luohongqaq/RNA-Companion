"""按角色资料、视觉选项和角色包组织角色的公开契约。

- profile.py 定义角色资料。Character 是创建、列表和详情共用的登记结果，
  CharacterConfig 保存可编辑的原文，CharacterProfile 提供渲染后的生成材料。
  PromptKind 和 AssetKind 限定可读取的提示词与图片种类。
- visual.py 定义视觉选项。CharacterVisuals 汇总角色可用的视觉清单，
  BackgroundAsset 和 ExpressionAsset 表示图片，VisualOption 表示姿势或表情，
  OutfitOption 表示服装和默认组合，SpriteDisplay 保存立绘显示标定参数。
- package.py 描述向导和正式角色共用的角色包约定。CARD_FILE、MANIFEST_FILE 和
  SYSTEM_PROMPT_FILE 指定文本文件，SELECTION_SECTIONS 规定角色卡章节顺序。
  ASSET_DIRECTORIES、MAX_IMAGE_BYTES 和 PNG_SIGNATURE 约束图片目录、大小和格式。
  Issue 描述检查问题，DraftPreview 是预览结果。向导草稿由 contracts.wizard 定义。
"""

from .profile import AssetKind, Character, CharacterConfig, CharacterProfile, PromptKind
from .visual import (
    BackgroundAsset,
    CharacterVisuals,
    ExpressionAsset,
    OutfitOption,
    SpriteDisplay,
    VisualOption,
)
from .package import (
    CARD_FILE, MANIFEST_FILE, SYSTEM_PROMPT_FILE, ASSET_DIRECTORIES,
    MAX_IMAGE_BYTES, PNG_SIGNATURE, SELECTION_SECTIONS, Issue, DraftPreview,
)

__all__ = [
    "CARD_FILE",
    "MANIFEST_FILE",
    "SYSTEM_PROMPT_FILE",
    "ASSET_DIRECTORIES",
    "MAX_IMAGE_BYTES",
    "PNG_SIGNATURE",
    "SELECTION_SECTIONS",
    "Issue",
    "DraftPreview",
    "AssetKind",
    "BackgroundAsset",
    "Character",
    "CharacterConfig",
    "CharacterProfile",
    "CharacterVisuals",
    "ExpressionAsset",
    "OutfitOption",
    "SpriteDisplay",
    "PromptKind",
    "VisualOption",
]
