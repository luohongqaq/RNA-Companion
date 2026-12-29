"""解析角色资源清单，检查视觉选项的引用和默认组合。

清单描述背景、服装、姿势、表情以及图片的对应关系。角色服务从中取得 CharacterVisuals，
渲染器按清单生成模型可选的名称。图片文件本身交给 image.py 检查。
"""

from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from pydantic import TypeAdapter, ValidationError

from ..domain.manifest import BackgroundCatalog, ExpressionCatalog, CharacterResourceManifest
from ..domain.validation import ERROR, WARNING, Issue
from .layout import MANIFEST_FILE
from .base import CharacterResource


# 清单格式版本与路径基准：校验靠这两个值判断"这份清单是不是我认识的格式"。
SUPPORTED_SCHEMA_VERSION = 1
FILE_BASE = "character_directory"


class CharacterManifest(CharacterResource):
    """清单文件：JSON 结构、语义约束，以及背景和立绘的清单规则。

    图片文件本身不在这里查，这里只管清单有没有把它们说清楚。

    Args:
        root: 角色包根目录。
    """

    _adapter = TypeAdapter(CharacterResourceManifest)

    @staticmethod
    def parse(text: str) -> CharacterResourceManifest:
        """按清单的领域结构读取 JSON，拒绝未声明字段和布尔值类型转换。

        Args:
            text: 文件、向导或配置编辑提供的清单原文。

        Returns:
            供资源检查与渲染共用的不可变清单。
        """
        return CharacterManifest._adapter.validate_json(text, strict=True, extra="forbid")

    def __init__(self, root: Path, overrides: Mapping[str, str] | None = None) -> None:
        """接入清单根目录与可选的待校验文本。"""
        super().__init__(root, overrides)
        self.data: CharacterResourceManifest | None = None

    @property
    def relative_path(self) -> str:
        """清单在角色目录里的文件名。

        Returns:
            固定为 manifest.json。
        """

        return MANIFEST_FILE

    @property
    def code_prefix(self) -> str:
        """这类资源的问题码前缀。

        Returns:
            pak.manifest。
        """

        return "pak.manifest"

    @property
    def label(self) -> str:
        """报错时怎么称呼它。

        Returns:
            角色清单。
        """

        return "角色清单"

    def validate(self) -> list[Issue]:
        """校验并解析清单；成功时把模型留在 data 里供调用方继续检查。

        Returns:
            问题列表；JSON 或字段不合法时只有那几条。
        """

        issues: list[Issue] = []
        text = self.read_text(issues)
        if text is None:
            return issues
        try:
            manifest = self.parse(text)
        except ValidationError as exc:
            if exc.errors()[0]["type"] == "json_invalid":
                issues.append(Issue("pak.manifest.parse", ERROR, MANIFEST_FILE, "角色清单不是合法 JSON。"))
                return issues
            for item in exc.errors()[:5]:
                field = ".".join(str(part) for part in item["loc"]) or MANIFEST_FILE
                issues.append(Issue("pak.manifest.schema", ERROR, field, f"清单字段不符合约定：{item['msg']}。", "字段名拼错、多写未定义的字段、类型不对都会这样。"))
            return issues
        issues.extend(self._check_fields(manifest))
        issues.extend(self._check_backgrounds(manifest.backgrounds))
        issues.extend(self._check_expressions(manifest.expression))
        self.data = manifest
        return issues

    def check(self, manifest: CharacterResourceManifest) -> list[Issue]:
        """校验一份已经解析好的清单，不读文件。

        这里只查清单自己的语义；角色卡、提示词和图片由 CharacterPackage.check() 接着查。
        包校验器走这里，不再把同一份清单解析第二遍。

        Args:
            manifest: 清单模型。

        Returns:
            问题列表，含提示级的。
        """

        issues = self._check_fields(manifest)
        issues.extend(self._check_backgrounds(manifest.backgrounds))
        issues.extend(self._check_expressions(manifest.expression))
        return issues

    def _check_fields(self, manifest: CharacterResourceManifest) -> list[Issue]:
        """校验版本、路径基准和清单里的身份字段。

        Args:
            manifest: 已经解析出来的清单。

        Returns:
            问题列表。
        """

        issues: list[Issue] = []
        if manifest.schema_version != SUPPORTED_SCHEMA_VERSION:
            issues.append(Issue("pak.manifest.version", ERROR, "schema_version", f"不支持的清单版本 {manifest.schema_version}，当前只支持 {SUPPORTED_SCHEMA_VERSION}。"))
        if manifest.file_base != FILE_BASE:
            issues.append(Issue("pak.manifest.file_base", ERROR, "file_base", f"file_base 必须是 {FILE_BASE}，实际是 {manifest.file_base}。"))
        if not manifest.character_id.strip():
            issues.append(Issue("pak.id.missing", ERROR, "character_id", "清单没有写 character_id。"))
        elif manifest.character_id != self._root.name:
            issues.append(Issue("pak.id.directory_mismatch", WARNING, "character_id", f"目录名 {self._root.name} 与 character_id {manifest.character_id} 不一致。", "目录名是磁盘上找这个包的入口，建议改成一致。"))
        if manifest.name is None or not manifest.name.strip():
            issues.append(Issue("pak.name.missing", ERROR, "name", "清单没有写角色名 name。"))
        if manifest.user_appellation is None or not manifest.user_appellation.strip():
            issues.append(Issue("pak.appellation.missing", ERROR, "user_appellation", "清单没有写角色对你的称呼 user_appellation。", "称呼是必填项：写角色平时怎么叫你，例如「主人」「哥哥」。"))
        return issues

    def _check_backgrounds(self, catalog: BackgroundCatalog) -> list[Issue]:
        """校验背景清单：至少一张、id 与文件名唯一、默认背景成立。

        Args:
            catalog: 清单里的背景配置。

        Returns:
            问题列表。
        """

        if not catalog.items:
            return [Issue("pak.background.missing", ERROR, "backgrounds.items", "清单里一张背景都没有。", "每个角色至少需要一张背景图。")]
        issues: list[Issue] = []
        ids = [item.id for item in catalog.items]
        names = [PurePosixPath(item.file).name for item in catalog.items]
        if len(ids) != len(set(ids)) or len(names) != len(set(names)):
            issues.append(Issue("pak.background.duplicate", ERROR, "backgrounds.items", "背景的 id 或文件名重复。", "图片地址用文件名，重名会让两张图指向同一个地址。"))
        if catalog.default_id is None:
            issues.append(Issue("pak.background.default", ERROR, "backgrounds.default_id", "有背景清单，却没有写默认背景。"))
        elif catalog.default_id not in ids:
            issues.append(Issue("pak.background.default", ERROR, "backgrounds.default_id", f"默认背景 {catalog.default_id} 不在背景清单里。"))
        return issues

    def _check_expressions(self, catalog: ExpressionCatalog | None) -> list[Issue]:
        """校验立绘清单：存在、名称唯一、引用闭合、默认组合可用。

        Args:
            catalog: 清单里的立绘配置；没写时为 None。

        Returns:
            问题列表。
        """

        if catalog is None:
            return [Issue("pak.expression.missing", ERROR, MANIFEST_FILE, "清单里没有立绘配置 expression。", "每个角色至少需要一张立绘；表情差分可以在同一份配置里加。")]
        issues: list[Issue] = []
        # 名字的比较口径和渲染时一致：都去空格。否则"站立"和" 站立 "能同时存在，
        # 模型输出"站立"会同时命中两个。
        pose_names = [pose.name.strip() for pose in catalog.poses.values()]
        if any(not name for name in pose_names):
            issues.append(Issue("pak.expression.empty_name", ERROR, "expression.poses", "姿势的中文名不能为空。", "模型按中文名选择姿势，空名字选不出来。"))
        elif len(pose_names) != len(set(pose_names)):
            issues.append(Issue("pak.expression.duplicate_name", ERROR, "expression.poses", "姿势的中文名重复。", "模型按中文名选择姿势，重名时无法确定用哪一个。"))
        enabled_names = [item.name.strip() for item in catalog.expressions.values() if item.enabled]
        if any(not name for name in enabled_names):
            issues.append(Issue("pak.expression.empty_name", ERROR, "expression.expressions", "表情的中文名不能为空。", "模型按中文名选择表情，空名字选不出来。"))
        elif len(enabled_names) != len(set(enabled_names)):
            issues.append(Issue("pak.expression.duplicate_name", ERROR, "expression.expressions", "启用的表情中文名重复。", "模型按中文名选择表情，重名时无法确定用哪一个。"))

        asset_ids: set[str] = set()
        combinations: set[tuple[str, str, str]] = set()
        files: set[str] = set()
        filenames: set[str] = set()
        enabled: set[tuple[str, str, str]] = set()
        for item in catalog.assets:
            combination = (item.outfit_id, item.pose_id, item.expression_id)
            if (not item.asset_id or item.asset_id in asset_ids or combination in combinations
                    or item.file in files or PurePosixPath(item.file).name in filenames):
                issues.append(Issue("pak.expression.duplicate", ERROR, f"expression.assets.{item.asset_id or '?'}", "立绘的 id、组合或文件名重复。"))
                continue
            asset_ids.add(item.asset_id)
            combinations.add(combination)
            files.add(item.file)
            filenames.add(PurePosixPath(item.file).name)
            if (item.outfit_id not in catalog.outfits or item.pose_id not in catalog.poses
                    or item.expression_id not in catalog.expressions):
                issues.append(Issue("pak.expression.reference", ERROR, f"expression.assets.{item.asset_id}", f"立绘 {item.asset_id} 引用了未声明的服装、姿势或表情。"))
                continue
            if item.enabled and not catalog.expressions[item.expression_id].enabled:
                issues.append(Issue("pak.expression.disabled", ERROR, f"expression.assets.{item.asset_id}", f"立绘 {item.asset_id} 已启用，但它引用的表情是禁用的。"))
            if item.enabled:
                enabled.add(combination)

        default = catalog.default
        if (default.outfit_id, default.pose_id, default.expression_id) not in enabled:
            issues.append(Issue("pak.expression.default", ERROR, "expression.default", "默认立绘不存在或已禁用。", "没有可用默认立绘时，角色第一次出现就没有形象。"))
        for outfit_id, outfit in catalog.outfits.items():
            if (outfit_id, outfit.default_pose_id, outfit.default_expression_id) not in enabled:
                issues.append(Issue("pak.expression.outfit_default", ERROR, f"expression.outfits.{outfit_id}", f"服装 {outfit_id} 的默认立绘不存在或已禁用。"))
        return issues
