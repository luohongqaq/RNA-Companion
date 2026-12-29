"""定义角色包的文件约定、校验问题与预览结果。

创建向导按约定准备候选包，角色服务复用正式读取规则进行校验和渲染。
"""

from dataclasses import dataclass

from .visual import CharacterVisuals


# 六节标题按角色卡里的书写顺序排列。
SELECTION_SECTIONS = ("身份", "核心品格", "关系立场", "人格使用边界", "注意力与认知", "日常陪伴基调")
CARD_FILE = "角色卡.md"
MANIFEST_FILE = "manifest.json"
# 语气提示词已经并入角色卡的"语言指纹"一节，不再单独成文件。
SYSTEM_PROMPT_FILE = "系统提示词.md"
ASSET_DIRECTORIES = ("background", "expression")
MAX_IMAGE_BYTES = 20 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class Issue:
    """一个校验问题。

    Attributes:
        code: 稳定的问题码，向导和测试都按它分支。
        level: error 阻断登记，warning 只提示。
        target: 出问题的文件或清单字段。
        message: 给用户看的一句话。
        hint: 怎么改；没有问题原因之外的补充时为空。
    """

    code: str
    level: str
    target: str
    message: str
    hint: str = ""


@dataclass(frozen=True)
class DraftPreview:
    """草稿当前样子的预览。

    Attributes:
        card: 渲染后的角色卡。
        system_prompt: 追加了输出契约的系统提示词。
        visuals: 视觉选项。
    """

    card: str
    system_prompt: str
    visuals: CharacterVisuals
