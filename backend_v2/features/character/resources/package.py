"""汇总角色目录内的资源检查，生成整包校验报告。

正式登记和向导审核共用此入口。单个文件交给相应资源检查，跨文件核对在这里进行，
例如清单引用的图片是否可用、目录里是否存在未使用的图片。登记表查重留给角色服务。
"""

from collections.abc import Mapping
from pathlib import Path

from .card import CharacterCard
from .image import CharacterImage
from ..domain.validation import WARNING, Issue, Report
from .layout import ASSET_DIRECTORIES, PROMPT_SECTIONS
from ..domain.manifest import CharacterResourceManifest
from .manifest import CharacterManifest
from .prompt import CharacterPrompt


class CharacterPackage:
    """一个角色包目录。

    每件资源自己知道要查什么；这里只管顺序，以及资源之间的引用（清单登记了哪些图）。

    Args:
        root: 角色包根目录。
        overrides: 用内存里的内容代替磁盘内容；改配置时先拿新内容校验。
    """

    def __init__(self, root: Path, overrides: Mapping[str, str] | None = None) -> None:
        """指定角色包根目录和校验时使用的文本覆盖值。"""
        self._root = root
        self._manifest = CharacterManifest(root, overrides)
        self._card = CharacterCard(root, overrides)
        self._prompts: tuple[CharacterPrompt, ...] = tuple(
            CharacterPrompt(root, filename, label, overrides)
            for filename, label in PROMPT_SECTIONS.items()
        )

    @property
    def manifest(self) -> CharacterResourceManifest | None:
        """解析成功的清单；校验失败时为 None。

        Returns:
            清单模型或 None。
        """

        return self._manifest.data

    def check(self, manifest: CharacterResourceManifest) -> list[Issue]:
        """校验一份已经解析好的清单，以及包里其余几件和它对不对得上。

        清单不再读文件：调用方已经按模型解析过（内存里拼出来的，或用户提交的），
        同一份清单不解析第二遍。角色卡、提示词和图片照常查，有 overrides 时用 overrides。
        手里没有解析好的清单时用 validate()。

        Args:
            manifest: 已经解析出来的清单。

        Returns:
            问题清单：清单 → 角色卡 → 提示词 → 图片 → 未被引用的图片。
        """

        issues = self._manifest.check(manifest)
        issues.extend(self._check_resources(manifest))
        return issues

    def validate(self) -> Report:
        """校验整个包：清单从文件里读，其余几件和 check() 查的是同一批。

        Returns:
            问题清单；清单读不出或不合法时，图片和"未被引用的图片"无从查起，其余照常报。
        """

        issues = self._manifest.validate()
        issues.extend(self._check_resources(self._manifest.data))
        return Report(tuple(issues))

    def _check_resources(self, manifest: CharacterResourceManifest | None) -> list[Issue]:
        """查清单之外的几件：角色卡、提示词、图片，以及有没有多余的图片。

        Args:
            manifest: 已经解析出来的清单；解析失败时为 None，依赖它的两项跳过。

        Returns:
            问题清单：角色卡 → 提示词 → 图片 → 未被引用的图片。
        """

        issues = self._card.validate()
        for prompt in self._prompts:
            issues.extend(prompt.validate())
        if manifest is not None:
            issues.extend(self._check_images(manifest))
            issues.extend(self._check_unused_images(manifest))
        return issues

    def _check_images(self, manifest: CharacterResourceManifest) -> list[Issue]:
        """逐张校验清单登记过的图片。

        Args:
            manifest: 已经解析出来的清单。

        Returns:
            问题列表。
        """

        issues: list[Issue] = []
        for item in manifest.backgrounds.items:
            issues.extend(CharacterImage(self._root, item.file, "background", f"背景 {item.id}").validate())
        if manifest.expression is not None:
            for item in manifest.expression.assets:
                issues.extend(CharacterImage(self._root, item.file, "expression", f"立绘 {item.asset_id}").validate())
        return issues

    def _check_unused_images(self, manifest: CharacterResourceManifest) -> list[Issue]:
        """找出目录里没有被清单引用的图片，只做提示。

        Args:
            manifest: 已经解析出来的清单。

        Returns:
            问题列表。
        """

        referenced = {item.file for item in manifest.backgrounds.items}
        if manifest.expression is not None:
            referenced.update(item.file for item in manifest.expression.assets)
        issues: list[Issue] = []
        for subdir in ASSET_DIRECTORIES:
            directory = self._root / subdir
            if not directory.is_dir():
                continue
            for path in sorted(directory.rglob("*.png")):
                relative = path.relative_to(self._root).as_posix()
                if relative not in referenced:
                    issues.append(Issue("pak.asset.unused", WARNING, relative, "图片没有被清单引用，不会出现在角色里。", "要么把它加进清单，要么删掉。"))
        return issues
