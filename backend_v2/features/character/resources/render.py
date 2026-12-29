"""把角色卡渲染成发给模型的正文。

角色服务和向导预览共用同一套渲染规则。称呼来自角色配置，姿势和表情列表由清单重建，
系统提示词按可用选项追加输出约定。渲染结果供调用方读取，不回写作者的原文。
"""

import json
import re
from collections.abc import Sequence

from ..domain.manifest import CharacterResourceManifest


# 卡片里这两段清单是清单文件的派生数据：manifest 才是事实来源，卡片里手抄一份必然漂移。
_POSES = re.compile(r"\{#\s*poses:begin.*?#\}.*?\{#\s*poses:end\s*#\}", re.S)
_EXPRESSIONS = re.compile(r"\{#\s*expressions:begin.*?#\}.*?\{#\s*expressions:end\s*#\}", re.S)
_COMMENTED_MARKER = re.compile(r"<!--\s*(\{#.*?#\})\s*-->", re.S)
_VARIABLE = re.compile(r"\{\{\s*user_name\s*(\|\s*json_string\s*)?\}\}")
_LEFTOVER_VARIABLE = re.compile(r"\{\{[^}]*\}\}")


class CharacterCardRenderer:
    """把角色卡模板渲染成模型使用的正文。

    称呼是唯一的模板变量，卡片里那两段允许列表按清单重建。没带标记的卡片原样保留，
    只替换称呼——手写的卡片不需要被强制套模板。
    """

    def render(
        self,
        text: str,
        manifest: CharacterResourceManifest,
        user_appellation: str,
    ) -> str:
        """渲染角色卡。

        Args:
            text: 角色卡原文。
            manifest: 角色清单；姿势和表情列表从它派生。
            user_appellation: 角色对用户的称呼。

        Returns:
            渲染后的正文。

        Raises:
            ValueError: 卡片里有没被替换掉的模板变量。
        """

        normalized = text.replace("\r\n", "\n")
        # 标记允许被写成 HTML 注释，渲染前先剥掉外层，让两种写法都认。
        normalized = _COMMENTED_MARKER.sub(lambda match: match.group(1), normalized)
        catalog = manifest.expression
        normalized = _POSES.sub(
            lambda _: self._bullets(
                [(pose.name.strip(), pose.description) for pose in catalog.available_poses()]
            ),
            normalized,
        )
        normalized = _EXPRESSIONS.sub(
            lambda _: self._bullets(
                [(item.name.strip(), item.description) for item in catalog.available_expressions()]
            ),
            normalized,
        )
        rendered = _VARIABLE.sub(
            lambda match: self._substitute(user_appellation, match.group(1)), normalized
        )
        leftover = _LEFTOVER_VARIABLE.search(rendered)
        if leftover is not None:
            raise ValueError(f"角色卡里有未替换的模板变量：{leftover.group(0)}")
        return rendered

    @staticmethod
    def _substitute(user_appellation: str, filter_: str | None) -> str:
        """把称呼替换进正文；带 json_string 过滤器时按 JSON 字符串转义。

        Args:
            user_appellation: 角色对用户的称呼。
            filter_: 命中的过滤器文本；None 表示没有过滤器。

        Returns:
            可以直接放进正文的称呼。
        """

        if filter_ is None:
            return user_appellation
        # 只转义内容，外层引号是卡片里写好的。
        return json.dumps(user_appellation, ensure_ascii=False)[1:-1]

    @staticmethod
    def _bullets(items: Sequence[tuple[str, str]]) -> str:
        """把名称与说明排版成卡片里的条目样式。

        Args:
            items: (名称, 说明) 列表。

        Returns:
            分号分隔、末条带句号的条目；没有条目时是空串。
        """

        if not items:
            return ""
        lines = [
            f"- `{name}`" + (f"：{description}" if description else "")
            for name, description in items
        ]
        if len(lines) == 1:
            return lines[0] + "。"
        return "；\n".join(lines[:-1]) + "\n" + lines[-1] + "。"


    @staticmethod
    def render_user_name(text: str, user_appellation: str) -> str:
        """把正文里的称呼变量替换成这个角色对用户的称呼。

        Args:
            text: 含 `{{ user_name }}` 的正文。
            user_appellation: 角色对用户的称呼。

        Returns:
            替换后的正文。
        """

        return _VARIABLE.sub(lambda match: CharacterCardRenderer._substitute(user_appellation, match.group(1)), text)

    @staticmethod
    def unknown_variables(text: str) -> list[str]:
        """找出写法不认识、渲染时会报错的模板表达式。

        校验和渲染必须认同一套语法，否则会变成"校验通过、渲染报错"。

        Args:
            text: 含模板表达式的正文。

        Returns:
            原样返回不认识的表达式，按出现顺序，同一个只报一次。
        """

        unknown = [
            match.group(0)
            for match in _LEFTOVER_VARIABLE.finditer(text)
            if _VARIABLE.fullmatch(match.group(0)) is None
        ]
        return list(dict.fromkeys(unknown))



class SystemPromptRenderer:
    """在用户写的说明后面追加固定的输出契约。

    契约是服务生成的派生段：JSON 格式和可选取值都来自清单，用户改不到。
    这样"用户把提示词改坏"最多影响说话方式，不会让解析拿不到 response_zh。
    """

    def render(self, text: str, manifest: CharacterResourceManifest) -> str:
        """渲染系统提示词。

        Args:
            text: 用户写的说明。
            manifest: 角色清单；可选的姿势和表情从它派生。

        Returns:
            说明 + 固定输出契约。
        """

        return f"{text.rstrip()}\n\n{self.contract(manifest)}"

    def contract(self, manifest: CharacterResourceManifest) -> str:
        """生成固定的输出契约。

        Args:
            manifest: 角色清单；可选的姿势和表情从它派生。

        Returns:
            输出契约正文。
        """

        catalog = manifest.expression
        # 名字统一去空格：清单查重和模型输出的匹配用的都是去过空格的名字。
        poses = "、".join(pose.name.strip() for pose in catalog.available_poses())
        expressions = "、".join(item.name.strip() for item in catalog.available_expressions())
        return (
            "## 输出格式（固定，不可编辑）\n\n"
            "只输出一个 JSON 对象，不要输出任何其它文字：\n"
            "{\n"
            '  "response_zh": "你本轮说出口的完整中文台词",\n'
            '  "visual": {\n'
            '    "pose_name": "……",\n'
            '    "expression_name": "……"\n'
            "  }\n"
            "}\n\n"
            f"pose_name 只能取：{poses}\n"
            f"expression_name 只能取：{expressions}\n"
        )
