"""图片资源：路径、存在性、大小和 PNG 文件头。

整包校验根据清单逐张检查背景和立绘，先限制允许的相对路径，再检查文件内容。
清单中各图片与姿势、表情的对应关系由 manifest.py 解释。
"""

from pathlib import Path

from ..domain.validation import ERROR, Issue
from .layout import MAX_IMAGE_BYTES, PNG_SIGNATURE, is_asset_path
from .base import CharacterResource


class CharacterImage(CharacterResource):
    """一张图片，背景和立绘共用。

    Args:
        root: 角色包根目录。
        relative: 清单里写的相对路径。
        subdir: 允许的子目录。
        label: 报错时怎么称呼这张图。
    """

    def __init__(self, root: Path, relative: str, subdir: str, label: str) -> None:
        """记录图片相对路径、允许的子目录和问题提示名称。"""
        super().__init__(root)
        self._relative = relative
        self._subdir = subdir
        self._label = label

    @property
    def relative_path(self) -> str:
        """图片在角色目录里的相对路径。

        Returns:
            清单里写的路径。
        """

        return self._relative

    @property
    def code_prefix(self) -> str:
        """这类资源的问题码前缀。

        Returns:
            pak.asset。
        """

        return "pak.asset"

    @property
    def label(self) -> str:
        """报错时怎么称呼它。

        Returns:
            构造时传入的称呼，例如"背景 卧室"。
        """

        return self._label

    def validate(self) -> list[Issue]:
        """校验路径、存在性、大小和格式。

        Returns:
            问题列表。
        """

        issues: list[Issue] = []
        if not is_asset_path(self._relative, self._subdir):
            issues.append(Issue("pak.asset.path", ERROR, self._relative, f"{self._label}的路径不合约定。", "图片只能放在 background/ 或 expression/ 下，写相对路径，扩展名用 .png。"))
            return issues
        # 字符串合法不代表文件就在目录里：符号链接能让解析后的路径跑到外面。
        allowed = (self._root / self._subdir).resolve()
        path = self.path.resolve()
        if not allowed.is_relative_to(self._root) or not path.is_relative_to(allowed):
            issues.append(Issue("pak.asset.path", ERROR, self._relative, f"{self._label}的路径超出了角色目录。"))
            return issues
        raw = self.read_bytes(issues)
        if raw is None:
            return issues
        if len(raw) > MAX_IMAGE_BYTES:
            issues.append(Issue("pak.asset.too_large", ERROR, self._relative, f"{self._label}的图片超过 {MAX_IMAGE_BYTES // (1024 * 1024)} MB。"))
        if not raw.startswith(PNG_SIGNATURE):
            issues.append(Issue("pak.asset.not_png", ERROR, self._relative, f"{self._label}的文件不是 PNG。", "改了扩展名的其它格式会显示不出来。"))
        return issues
