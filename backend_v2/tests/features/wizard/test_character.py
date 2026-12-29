"""创建角色向导：草稿、校验、预览、提交。"""

import json
from contextlib import asynccontextmanager

import pytest

from features.character import CHARACTER_SCHEMA, build_character_service
from features.wizard import CharacterWizardService
from contracts.character import SELECTION_SECTIONS
from features.character.resources.layout import CARD_FILE, MANIFEST_FILE, SYSTEM_PROMPT_FILE
from features.wizard.character import DEFAULT_SYSTEM_PROMPT
from contracts.character import DraftPreview
from contracts.wizard import CharacterDraft, DraftCheck, DraftIssue
from features.wizard.character.draft import DraftSnapshot
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.errors import InvalidInputError, InvalidStateError, NotFoundError
from tests.support.character_package import ONE_PIXEL_PNG, build_package, default_manifest


@asynccontextmanager
async def open_wizard(tmp_path):
    """建库和服务，交出向导。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        yield CharacterWizardService(
            tmp_path / "drafts",
            find_character=service.find_character_by_name,
            create_character=service.create_character,
            check_package=service.check_package,
            preview_package=service.preview_package,
        )


async def fill(wizard, draft):
    """把草稿填到可以提交的程度。"""
    sections = {section: f"{section}的内容。" for section in SELECTION_SECTIONS}
    sections["身份"] = "你是{{ user_name }}的助手。"
    updated = await wizard.update_draft(draft.draft_id, {
        "name": "小助手",
        "user_appellation": "主人",
        "sections": sections,
        "extra": "",
        "system_prompt": "你是小助手。",
    })
    await wizard.add_asset(updated.draft_id, "background", "房间", "room.png", ONE_PIXEL_PNG)
    return await wizard.add_asset(updated.draft_id, "expression", "平静", "calm.png", ONE_PIXEL_PNG)


async def test_new_draft_starts_empty_with_default_prompt(tmp_path):
    async with open_wizard(tmp_path) as wizard:
        draft = await wizard.create_draft()

    assert isinstance(draft, CharacterDraft)
    assert draft.name == ""
    assert set(draft.sections) == set(SELECTION_SECTIONS)
    assert draft.system_prompt == DEFAULT_SYSTEM_PROMPT
    assert draft.backgrounds == () and draft.expressions == ()


@pytest.mark.parametrize("content", ["[]", "null", '{"backgrounds": [1]}'])
async def test_list_skips_drafts_with_the_wrong_shape(tmp_path, content):
    async with open_wizard(tmp_path) as wizard:
        healthy = await wizard.create_draft()
        broken = tmp_path / "drafts" / "draft_broken"
        broken.mkdir()
        (broken / "draft.json").write_text(content, encoding="utf-8")
        drafts = await wizard.list_drafts()

    assert [item.draft_id for item in drafts] == [healthy.draft_id]


async def test_empty_draft_reports_each_step(tmp_path):
    async with open_wizard(tmp_path) as wizard:
        draft = await wizard.create_draft()
        issues = (await wizard.check_draft(draft.draft_id)).issues

    steps = {issue.step for issue in issues if issue.level == "error"}
    codes = {issue.code for issue in issues if issue.level == "error"}
    assert steps == {"basic", "card", "images"}
    assert "pak.name.missing" in codes
    assert "pak.card.section_missing" in codes
    assert "pak.background.missing" in codes


async def test_complete_draft_passes_and_renders(tmp_path):
    async with open_wizard(tmp_path) as wizard:
        draft = await wizard.create_draft()
        await fill(wizard, draft)
        issues = (await wizard.check_draft(draft.draft_id)).issues
        preview = await wizard.preview_draft(draft.draft_id)

    assert [issue for issue in issues if issue.level == "error"] == []
    # 称呼被替换，六节齐全。
    assert "你是主人的助手。" in preview.card
    assert "{{ user_name }}" not in preview.card
    # 输出契约只出现在渲染结果里。
    assert "## 输出格式（固定，不可编辑）" in preview.system_prompt
    assert "{{ user_name }}" not in preview.system_prompt
    assert "## 输出格式" not in "你是小助手。"
    assert preview.system_prompt.startswith("你是小助手。")
    assert isinstance(preview, DraftPreview)
    assert preview.visuals.poses[0].name == "正面自然站姿"
    assert [item.name for item in preview.visuals.expressions] == ["平静"]


async def test_check_and_preview_do_not_write_the_package(tmp_path):
    async with open_wizard(tmp_path) as wizard:
        draft = await fill(wizard, await wizard.create_draft())
        package = tmp_path / "drafts" / draft.draft_id / draft.draft_id
        before = sorted(path.relative_to(package).as_posix() for path in package.rglob("*"))

        assert [issue for issue in (await wizard.check_draft(draft.draft_id)).issues if issue.level == "error"] == []
        await wizard.preview_draft(draft.draft_id)
        after = sorted(path.relative_to(package).as_posix() for path in package.rglob("*"))
        character = await wizard.commit_draft(draft.draft_id)
        committed = tmp_path / "characters" / character.character_id

    # 校验和预览只读内存里拼出来的内容，包里没有多出任何文件。
    assert after == before
    assert not (package / CARD_FILE).exists()
    # 三份文本到提交时才写，并且跟着包进了正式角色目录。
    assert all((committed / name).is_file() for name in (CARD_FILE, MANIFEST_FILE, SYSTEM_PROMPT_FILE))


async def test_duplicate_name_is_reported_before_commit(tmp_path):
    # 已经有一个叫"小助手"的角色；草稿里的名字也是它。
    manifest = default_manifest("draft")
    manifest["name"] = "小助手"
    package = build_package(tmp_path / "staging", "draft", manifest=manifest)
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        await service.create_character(package)
        wizard = CharacterWizardService(
            tmp_path / "drafts",
            find_character=service.find_character_by_name,
            create_character=service.create_character,
            check_package=service.check_package,
            preview_package=service.preview_package,
        )
        draft = await wizard.create_draft()
        await fill(wizard, draft)
        issues = (await wizard.check_draft(draft.draft_id)).issues

    taken = [issue for issue in issues if issue.code == "pak.name.taken"]
    assert len(taken) == 1
    assert taken[0].step == "basic"


async def test_commit_creates_a_character_and_drops_the_draft(tmp_path):
    async with open_wizard(tmp_path) as wizard:
        draft = await wizard.create_draft()
        await fill(wizard, draft)
        character = await wizard.commit_draft(draft.draft_id)

        with pytest.raises(NotFoundError):
            await wizard.get_draft(draft.draft_id)

    assert character.character_id.startswith("char_")
    assert character.name == "小助手"
    assert character.user_appellation == "主人"
    assert (tmp_path / "characters" / character.character_id / "manifest.json").is_file()


async def test_discard_removes_the_draft(tmp_path):
    async with open_wizard(tmp_path) as wizard:
        draft = await wizard.create_draft()
        await wizard.discard_draft(draft.draft_id)

        with pytest.raises(NotFoundError):
            await wizard.get_draft(draft.draft_id)
        assert await wizard.list_drafts() == []


async def test_discard_reports_failure_instead_of_pretending_success(tmp_path, monkeypatch):
    def refuse_to_remove(*args, **kwargs):
        raise OSError("目录被占用")

    monkeypatch.setattr("features.wizard.character.draft_store.shutil.rmtree", refuse_to_remove)

    async with open_wizard(tmp_path) as wizard:
        draft = await wizard.create_draft()
        with pytest.raises(InvalidStateError, match="草稿删不掉"):
            await wizard.discard_draft(draft.draft_id)


def test_legacy_draft_restores_missing_sections_and_default_prompt():
    draft = DraftSnapshot.restore({"draft_id": "old", "sections": {"身份": "旧内容"}})
    assert draft.sections["身份"] == "旧内容"
    assert draft.sections["日常陪伴基调"] == ""
    assert draft.system_prompt == DEFAULT_SYSTEM_PROMPT
    assert DraftSnapshot.restore(DraftSnapshot.serialize(draft)) == draft


def test_only_errors_block_a_draft():
    warning = DraftIssue("card", "short", "warning", "card", "内容较短")
    error = DraftIssue("basic", "missing", "error", "name", "缺少名字")
    assert DraftCheck((warning,)).ok
    assert not DraftCheck((warning, error)).ok


def test_legacy_expression_recovers_standing_pose():
    legacy = {
        "draft_id": "old",
        "expressions": [{"asset_id": "smile", "name": "微笑", "file": "expression/smile.png"}],
    }
    draft = DraftSnapshot.restore(legacy)
    assert draft.poses == {"standing": "正面自然站姿"}
    assert draft.expressions[0].pose_id == "standing"
    assert draft.outfits == {"default": "默认"}
    assert draft.pose_outfits == {"standing": "default"}
    assert DraftSnapshot.restore(DraftSnapshot.serialize(draft)) == draft


async def test_patch_preserves_other_sections_and_rejects_internal_fields(tmp_path):
    async with open_wizard(tmp_path) as wizard:
        draft = await wizard.create_draft()
        await wizard.update_draft(draft.draft_id, {"name": "保留", "sections": {"身份": "旧内容"}})
        updated = await wizard.update_draft(draft.draft_id, {"sections": {"核心品格": "认真"}})
        assert updated.name == "保留"
        assert updated.sections["身份"] == "旧内容"
        assert updated.sections["核心品格"] == "认真"
        with pytest.raises(InvalidInputError):
            await wizard.update_draft(draft.draft_id, {"draft_id": "other"})
        assert await wizard.get_draft(draft.draft_id) == updated


async def test_edit_legacy_draft_preserves_image_and_restores_missing_fields(tmp_path):
    folder = tmp_path / "drafts" / "old"
    image = folder / "old/background/room.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(ONE_PIXEL_PNG)
    asset = {"asset_id": "room", "name": "房间", "file": "background/room.png"}
    legacy = {"draft_id": "old", "sections": {"身份": "旧内容"}, "backgrounds": [asset]}
    path = folder / "draft.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")

    async with open_wizard(tmp_path) as wizard:
        updated = await wizard.update_draft("old", {"name": "新名字"})
        assert await wizard.get_draft("old") == updated
        assert await wizard.read_asset("old", "room") == ONE_PIXEL_PNG

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["backgrounds"] == [asset]
    assert saved["sections"] == {**dict.fromkeys(SELECTION_SECTIONS, ""), "身份": "旧内容"}
    assert saved["system_prompt"] == DEFAULT_SYSTEM_PROMPT
