"""提示词文件：存在、可读、非空，且不重复手写输出格式。

整包校验通过这里检查作者提供的提示词。输出约定随可用视觉选项变化，
由 SystemPromptRenderer 在渲染时追加，避免与手写内容冲突。
"""

from collections.abc import Mapping
from pathlib import Path

from ..domain.validation import ERROR, WARNING, Issue
from .base import CharacterResource


# 作者不该在提示词里手写这两样：输出契约由 SystemPromptRenderer 追加。
_OUTPUT_CONTRACT = ('"response_zh"', "## 输出格式")


class CharacterPrompt(CharacterResource):
    """一份提示词文件。

    Args:
        root: 角色包根目录。
        filename: 角色目录里的文件名。
        label: 报错时怎么称呼它。
    """

    def __init__(
        self,
        root: Path,
        filename: str,
        label: str,
        overrides: Mapping[str, str] | None = None,
    ) -> None:
        """指定提示词文件、显示名称和校验时的文本来源。"""
        super().__init__(root, overrides)
        self._filename = filename
        self._label = label

    @property
    def relative_path(self) -> str:
        """提示词在角色目录里的文件名。

        Returns:
            构造时传入的文件名。
        """

        return self._filename

    @property
    def code_prefix(self) -> str:
        """这类资源的问题码前缀。

        Returns:
            pak.prompt。
        """

        return "pak.prompt"

    @property
    def label(self) -> str:
        """报错时怎么称呼它。

        Returns:
            构造时传入的称呼，例如"系统提示词"。
        """

        return self._label

    def validate(self) -> list[Issue]:
        """校验文件存在、可读、不是空白，并且没有手写输出格式。

        输出契约由 `SystemPromptRenderer` 追加；作者再写一份，模型面前就有两个格式。

        Returns:
            问题列表。
        """

        issues: list[Issue] = []
        text = self.read_text(issues)
        if text is None:
            return issues
        if not text.strip():
            issues.append(Issue("pak.prompt.empty", ERROR, self._filename, f"{self._label}是空文件。", "不需要额外内容时写一句占位说明，不要留空。"))
        elif any(marker in text for marker in _OUTPUT_CONTRACT):
            # 输出契约由服务追加；作者再写一份，模型面前就有两个格式，容易照错的那份。
            issues.append(Issue(
                "pak.prompt.output_contract", WARNING, self._filename,
                f"{self._label}里又写了一份输出格式。",
                "输出格式由服务追加成固定契约；这里只写说话方式和行为约束。",
            ))
        return issues
