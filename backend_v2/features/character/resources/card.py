"""角色卡：六节标题、模板变量和它们的校验。

整包校验通过 CharacterCard 检查必需章节和不支持的占位符，返回可定位的问题。
六节标题顺序与向导共用，称呼替换和视觉选项渲染由 render.py 负责。
"""

import re

from contracts.character import SELECTION_SECTIONS
from ..domain.validation import ERROR, Issue
from .layout import CARD_FILE
from .base import CharacterResource
from .render import CharacterCardRenderer


_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


class CharacterCard(CharacterResource):
    """角色卡文件：六节标题各一次，模板变量只认 user_name。

    Args:
        root: 角色包根目录。
    """

    @property
    def relative_path(self) -> str:
        """角色卡在角色目录里的文件名。

        Returns:
            固定为 角色卡.md。
        """

        return CARD_FILE

    @property
    def code_prefix(self) -> str:
        """这类资源的问题码前缀。

        Returns:
            pak.card。
        """

        return "pak.card"

    @property
    def label(self) -> str:
        """报错时怎么称呼它。

        Returns:
            角色卡。
        """

        return "角色卡"

    def validate(self) -> list[Issue]:
        """校验六节标题和模板变量。

        Returns:
            问题列表；文件读不出来时只有那一条。
        """

        issues: list[Issue] = []
        text = self.read_text(issues)
        if text is None:
            return issues
        for section, count in self.section_counts(text).items():
            if count == 0:
                issues.append(Issue("pak.card.section_missing", ERROR, CARD_FILE, f"角色卡缺少“{section}”一节。", "六节标题各写一次，用 ## 开头。"))
            elif count > 1:
                issues.append(Issue("pak.card.section_duplicate", ERROR, CARD_FILE, f"角色卡的“{section}”出现了 {count} 次。", "六节标题各写一次，用 ## 开头。"))
        for raw in CharacterCardRenderer.unknown_variables(text):
            issues.append(Issue("pak.card.template_variable", ERROR, CARD_FILE, f"角色卡用了不认识的模板写法 {raw}。", "只接受 {{ user_name }} 或 {{ user_name | json_string }}，其它写法在渲染时会报错。"))
        return issues

    @staticmethod
    def scan_headings(text: str) -> list[tuple[int, int, str]]:
        """扫描标题行，返回行号、层级和标题。

        代码块里的行不算标题：示例里常抄着别的角色卡，把示例当结构会让校验误判。

        Args:
            text: 角色卡正文。

        Returns:
            按出现顺序排列的 (行号, 层级, 标题)。
        """

        lines = text.splitlines(keepends=True)
        headings: list[tuple[int, int, str]] = []
        fence: str | None = None
        for index, line in enumerate(lines):
            stripped = line.lstrip()
            if stripped.startswith(("```", "~~~")):
                marker = stripped[:3]
                if fence is None:
                    fence = marker
                elif marker == fence:
                    fence = None
                continue
            if fence is not None:
                continue
            match = _HEADING.match(line)
            if match is not None:
                headings.append((index, len(match[1]), match[2]))
        return headings

    @classmethod
    def section_counts(cls, text: str) -> dict[str, int]:
        """统计六节标题各出现几次。

        Args:
            text: 角色卡正文。

        Returns:
            按 SELECTION_SECTIONS 的顺序给出每一节的次数；没出现的节计 0。
        """

        names = [title for _, _, title in cls.scan_headings(text)]
        return {section: names.count(section) for section in SELECTION_SECTIONS}

