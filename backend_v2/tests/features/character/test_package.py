"""锁定角色包的校验项：哪些错误阻断登记，哪些只是提示。"""

from pathlib import Path

from features.character import CharacterService
from features.character.resources.manifest import CharacterManifest
from features.character.resources.package import CharacterPackage
from tests.support.character_package import (
    BACKGROUND_FILE,
    CARD_TEXT,
    EXPRESSION_FILE,
    ONE_PIXEL_PNG,
    build_package,
    default_manifest,
)


def codes(directory: Path) -> list[str]:
    """返回这个包的问题码。

    Args:
        directory: 角色包目录。

    Returns:
        与发现顺序一致的问题码列表。
    """
    return list(CharacterService.validate_package(directory).codes)


def test_valid_package_has_no_issues(tmp_path):
    # 一张背景、一种表情就够；表情差分是可选的多张立绘。
    report = CharacterService.validate_package(build_package(tmp_path))

    assert report.issues == ()
    assert report.ok


def test_missing_manifest_blocks_registration(tmp_path):
    assert codes(build_package(tmp_path, skip=("manifest.json",))) == ["pak.manifest.missing"]


def test_broken_json_is_reported(tmp_path):
    assert codes(build_package(tmp_path, manifest="{")) == ["pak.manifest.parse"]


def test_unknown_manifest_field_is_reported(tmp_path):
    data = default_manifest()
    data["unexpected"] = 1

    assert "pak.manifest.schema" in codes(build_package(tmp_path, manifest=data))


def test_unsupported_schema_version_is_reported(tmp_path):
    data = default_manifest()
    data["schema_version"] = 2

    assert "pak.manifest.version" in codes(build_package(tmp_path, manifest=data))


def test_missing_appellation_is_reported(tmp_path):
    data = default_manifest()
    del data["user_appellation"]

    assert codes(build_package(tmp_path, manifest=data)) == ["pak.appellation.missing"]


def test_blank_appellation_is_reported(tmp_path):
    # 称呼是必填项，空字符串等于没写：角色卡里的 {{ user_name }} 得替换成一句真实的称呼。
    data = default_manifest()
    data["user_appellation"] = "   "

    assert codes(build_package(tmp_path, manifest=data)) == ["pak.appellation.missing"]


def test_missing_card_section_is_reported(tmp_path):
    directory = build_package(tmp_path, card=CARD_TEXT.replace("## 核心品格", "## 性格"))
    report = CharacterService.validate_package(directory)

    missing = [issue for issue in report.issues if issue.code == "pak.card.section_missing"]
    assert len(missing) == 1
    assert "核心品格" in missing[0].message
    assert not report.ok


def test_duplicate_card_section_is_reported(tmp_path):
    card = CARD_TEXT + "\n## 关系立场\n\n再写一遍。\n"

    assert "pak.card.section_duplicate" in codes(build_package(tmp_path, card=card))


def test_heading_inside_code_block_is_not_a_section(tmp_path):
    # 示例里常抄着别的角色卡；代码块里的标题不算结构，否则会误报重复。
    card = CARD_TEXT + "\n```\n## 核心品格\n```\n"

    assert CharacterService.validate_package(build_package(tmp_path, card=card)).issues == ()


def test_unknown_template_variable_is_reported(tmp_path):
    directory = build_package(tmp_path, card=CARD_TEXT.replace("{{ user_name }}", "{{ user }}"))

    assert codes(directory) == ["pak.card.template_variable"]


def test_empty_prompt_is_reported(tmp_path):
    directory = build_package(tmp_path)
    (directory / "系统提示词.md").write_text("  \n", encoding="utf-8")

    assert codes(directory) == ["pak.prompt.empty"]


def test_prompt_writing_its_own_output_contract_is_reported(tmp_path):
    # 输出格式由服务追加；作者再写一份，模型面前就有两个格式。
    directory = build_package(tmp_path)
    (directory / "系统提示词.md").write_text(
        "你是小助手。\n\n输出内容：\n{ \"response_zh\": \"……\" }\n", encoding="utf-8"
    )

    report = CharacterService.validate_package(directory)
    output = [issue for issue in report.issues if issue.code == "pak.prompt.output_contract"]

    assert len(output) == 1
    assert output[0].level == "warning"


def test_missing_prompt_is_reported(tmp_path):
    assert codes(build_package(tmp_path, skip=("系统提示词.md",))) == ["pak.prompt.missing"]


def test_asset_path_must_stay_inside_its_directory(tmp_path):
    data = default_manifest()
    data["backgrounds"]["items"][0]["file"] = "background/../evil.png"

    assert "pak.asset.path" in codes(build_package(tmp_path, manifest=data))


def test_missing_image_is_reported(tmp_path):
    assert codes(build_package(tmp_path, skip=(EXPRESSION_FILE,))) == ["pak.asset.missing"]


def test_image_must_be_png(tmp_path):
    directory = build_package(tmp_path)
    (directory / EXPRESSION_FILE).write_bytes(b"GIF89a")

    assert codes(directory) == ["pak.asset.not_png"]


def test_disabled_default_expression_is_reported(tmp_path):
    data = default_manifest()
    data["expression"]["assets"][0]["enabled"] = False

    assert "pak.expression.default" in codes(build_package(tmp_path, manifest=data))


def test_unreferenced_image_is_only_a_warning(tmp_path):
    directory = build_package(tmp_path)
    (directory / "background" / "extra.png").write_bytes(ONE_PIXEL_PNG)
    report = CharacterService.validate_package(directory)

    assert report.ok
    assert report.codes == ("pak.asset.unused",)


def test_directory_name_mismatch_is_only_a_warning(tmp_path):
    data = default_manifest()
    data["character_id"] = "char_other"
    report = CharacterService.validate_package(build_package(tmp_path, manifest=data))

    assert report.ok
    assert report.codes == ("pak.id.directory_mismatch",)


def test_package_without_images_is_rejected(tmp_path):
    # 背景和立绘各要一张；可选的是表情差分，不是这两张图。
    data = default_manifest()
    data["backgrounds"] = {"items": []}
    data.pop("expression")
    directory = build_package(tmp_path, manifest=data, skip=(BACKGROUND_FILE, EXPRESSION_FILE))

    assert codes(directory) == ["pak.background.missing", "pak.expression.missing"]


def test_backgrounds_without_default_are_reported(tmp_path):
    data = default_manifest()
    data["backgrounds"]["default_id"] = None

    assert "pak.background.default" in codes(build_package(tmp_path, manifest=data))


def test_report_keeps_discovery_order(tmp_path):
    directory = build_package(
        tmp_path, skip=("manifest.json", "角色卡.md", "系统提示词.md"),
    )

    assert codes(directory) == [
        "pak.manifest.missing",
        "pak.card.missing",
        "pak.prompt.missing",
    ]


def test_check_with_a_parsed_manifest_finds_what_validate_finds(tmp_path):
    # 手里已经有解析好的清单时走 check()：结果要和"读文件再校验"的 validate() 一样。
    package = build_package(tmp_path, skip=(BACKGROUND_FILE,))
    manifest = CharacterManifest.parse(
        (package / "manifest.json").read_text(encoding="utf-8-sig")
    )

    through_check = [issue.code for issue in CharacterPackage(package).check(manifest)]
    through_validate = [issue.code for issue in CharacterPackage(package).validate().issues]

    assert through_check == through_validate == ["pak.asset.missing"]


def test_manifest_rejects_unknown_nested_fields(tmp_path):
    data = default_manifest()
    data["backgrounds"]["items"][0]["unexpected"] = "x"
    assert "pak.manifest.schema" in codes(build_package(tmp_path, manifest=data))


def test_manifest_rejects_coerced_booleans(tmp_path):
    data = default_manifest()
    data["expression"]["assets"][0]["enabled"] = "false"
    assert "pak.manifest.schema" in codes(build_package(tmp_path, manifest=data))
