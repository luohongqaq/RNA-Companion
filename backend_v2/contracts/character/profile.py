"""定义角色登记信息、编辑配置、生成资料和资源种类。

角色服务和仓储共用登记结果。编辑器读写原始清单、角色卡和系统提示词，
回复与压缩使用渲染后的资料。路由用枚举限定资源种类，文件校验和路径检查
由角色模块负责。具体的图片和视觉选项见 visual.py。
"""

from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True)
class Character:
    """登记进库的一个角色。

    Attributes:
        character_id: 角色标识，也是目录名。
        name: 角色名。
        user_appellation: 角色怎么称呼用户。
        resource_path: 角色目录相对角色根目录的路径。
    """

    character_id: str
    name: str
    user_appellation: str
    resource_path: str


@dataclass(frozen=True)
class CharacterConfig:
    """一个角色的全部可编辑配置。

    Attributes:
        manifest: 清单 JSON。
        card: 角色卡正文。
        system_prompt: 系统提示词正文。
    """

    manifest: dict
    card: str
    system_prompt: str


class PromptKind(StrEnum):
    """可读取的提示词种类。"""

    SYSTEM = "system"


class AssetKind(StrEnum):
    """可读取的图片种类。"""

    BACKGROUND = "background"
    EXPRESSION = "expression"


# 角色卡中仅面向回复演出的章节标题；检索、选材与总结等后台任务过滤这些章节以节省 Token 并避免格式冲突。
_REPLY_ONLY_CARD_HEADINGS = frozenset({
    "视觉表达",
    "语言指纹",
    "固定示例",
    "每轮生成锚点",
})


@dataclass(frozen=True)
class CharacterProfile:
    """生成材料里的角色部分：名字、称呼、渲染后的角色卡与系统提示词。

    Attributes:
        name: 角色名。
        user_appellation: 角色怎么称呼用户。
        card: 渲染后的角色卡（称呼已替换、列表已重建）。
        system_prompt: 追加了输出契约的系统提示词。
    """

    name: str
    user_appellation: str
    card: str
    system_prompt: str

    def to_context(self) -> dict:
        """返回完整角色上下文 `CHARACTER_CONTEXT`（含回复系统提示词）。

        Returns:
            四个字段组成的字典；键名沿用模型协议，不随类字段改名。
        """
        return {
            "name": self.name,
            "user_appellation": self.user_appellation,
            "card": self.card,
            "system_prompt": self.system_prompt,
        }

    def to_background_context(self) -> dict[str, str]:
        """返回不含回复演出与格式指令的角色背景上下文。

        省略仅用于回复生成的 `system_prompt`（避免 JSON 输出格式冲突），
        并剔除角色卡中视觉表达、语言指纹、固定示例与每轮生成锚点章节，
        供记忆召回、总结等只需了解角色身份与关系立场的非回复任务使用。

        Returns:
            只包含 `name`、`user_appellation` 与精简 `card` 的字典。
        """
        return {
            "name": self.name,
            "user_appellation": self.user_appellation,
            "card": self._remove_reply_only_sections(self.card),
        }

    @staticmethod
    def _remove_reply_only_sections(card: str) -> str:
        """按 Markdown 二级标题剔除纯回复演出章节，无对应标题的简短角色卡原样保留。

        Args:
            card: 完整渲染后的角色卡文本。

        Returns:
            仅保留身份、品格、关系立场与认知边界的精简角色卡文本。
        """
        kept_lines: list[str] = []
        skipping = False
        for line in card.splitlines():
            stripped = line.strip()
            if stripped.startswith("## ") and not stripped.startswith("### "):
                heading = stripped[3:].strip()
                skipping = heading in _REPLY_ONLY_CARD_HEADINGS
            if not skipping:
                kept_lines.append(line)
        return "\n".join(kept_lines).strip()
