"""为角色包内的单项资源提供路径解析与读取规则。

卡片、提示词和清单校验可优先读取待保存的文本，让调用方在写盘前检查修改。
读取失败时收集问题，具体内容由各资源的校验器判断。
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path

from ..domain.validation import ERROR, Issue


class CharacterResource(ABC):
    """角色包里的一件资源，通常是一个文件。

    子类只需要声明自己的路径、问题码前缀和称呼，读文件、缺失和编码错误由基类统一记成问题；
    每件资源自己的规则写在 validate() 里。

    Args:
        root: 角色包根目录。
        overrides: 用内存里的内容代替磁盘内容；改配置时拿新内容先校验一遍。
    """

    def __init__(self, root: Path, overrides: Mapping[str, str] | None = None) -> None:
        """记录资源根目录和校验时优先使用的文本。"""
        self._root = root
        self._overrides = overrides or {}

    @property
    @abstractmethod
    def relative_path(self) -> str:
        """相对角色目录的路径，报问题时当作 target。"""

    @property
    @abstractmethod
    def code_prefix(self) -> str:
        """这一类资源的问题码前缀，例如 pak.card。"""

    @property
    def label(self) -> str:
        """报错时怎么称呼这件资源。

        Returns:
            子类没覆盖时用"资源文件"。
        """

        return "资源文件"

    @property
    def path(self) -> Path:
        """资源在磁盘上的绝对路径。

        Returns:
            角色目录下的路径。
        """

        return self._root / self.relative_path

    @abstractmethod
    def validate(self) -> list[Issue]:
        """校验这件资源。

        Returns:
            问题列表；按发现顺序排列。
        """

    def read_bytes(self, issues: list[Issue]) -> bytes | None:
        """读取整个文件，把缺失和读取失败记成问题。

        Args:
            issues: 收集问题的列表。

        Returns:
            文件内容；不存在或读不出来时为 None。
        """

        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            issues.append(Issue(f"{self.code_prefix}.missing", ERROR, self.relative_path, f"{self.label}不存在。"))
            return None
        except OSError:
            issues.append(Issue(f"{self.code_prefix}.unreadable", ERROR, self.relative_path, f"{self.label}无法读取。"))
            return None

    def read_text(self, issues: list[Issue]) -> str | None:
        """按 UTF-8 读取文本，把解码失败记成问题。

        Args:
            issues: 收集问题的列表。

        Returns:
            文件正文；不存在或不是 UTF-8 时为 None。
        """

        override = self._overrides.get(self.relative_path)
        if override is not None:
            return override
        raw = self.read_bytes(issues)
        if raw is None:
            return None
        try:
            return raw.decode("utf-8-sig")
        except UnicodeError:
            issues.append(Issue(f"{self.code_prefix}.unreadable", ERROR, self.relative_path, f"{self.label}不是 UTF-8 文本。"))
            return None
