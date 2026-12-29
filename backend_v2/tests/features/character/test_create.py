"""登记只有一种：一定新建；标识由服务生成，角色名唯一。"""

import json
from pathlib import Path

import pytest

from contracts.character import Character, CharacterConfig
from features.character import CHARACTER_SCHEMA, CharacterService, SQLiteCharacterStore, build_character_service
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.errors import InvalidInputError, InvalidStateError, NotFoundError
from tests.support.character_package import build_package, default_manifest


def stage(tmp_path, name="测试角色", package_name="draft"):
    """在角色目录之外建一个待登记的角色包。"""
    manifest = default_manifest(package_name)
    manifest["name"] = name
    return build_package(tmp_path / "staging", package_name, manifest=manifest)


async def test_create_generates_id_and_moves_the_package(tmp_path):
    package = stage(tmp_path)

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        character = await service.create_character(package)
        characters = await service.list_characters()
        on_disk = tmp_path / "characters" / character.character_id
        manifest = json.loads((on_disk / "manifest.json").read_text(encoding="utf-8"))

    assert character.character_id.startswith("char_")
    assert character.character_id != "draft"
    assert character.name == "测试角色"
    # 包是被挪进来的，不是复制：原目录不在了。
    assert on_disk.is_dir()
    assert not package.exists()
    # 清单里的标识跟着新目录名走，否则下一次校验会报目录名不一致。
    assert manifest["character_id"] == character.character_id
    assert isinstance(character, Character)
    assert characters == [character]


async def test_duplicate_name_is_rejected(tmp_path):
    first = stage(tmp_path, package_name="draft")
    second = stage(tmp_path, package_name="draft2")

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        await service.create_character(first)
        with pytest.raises(InvalidStateError, match="角色名已存在"):
            await service.create_character(second)
        assert len(await service.list_characters()) == 1


async def test_renaming_to_a_taken_name_is_rejected_before_writing(tmp_path):
    first = stage(tmp_path, package_name="draft")
    second = stage(tmp_path, name="另一个角色", package_name="draft2")

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        await service.create_character(first)
        other = await service.create_character(second)

        config = await service.get_config(other.character_id)
        assert isinstance(config, CharacterConfig)
        config.manifest["name"] = "测试角色"
        with pytest.raises(InvalidStateError, match="角色名已存在"):
            await service.save_config(other.character_id, config)

        # 文件和表都还是旧名字。
        assert (await service.get_character(other.character_id)).name == "另一个角色"
        assert (await service.get_config(other.character_id)).manifest["name"] == "另一个角色"

        # 名字没变不算撞名。
        config.manifest["name"] = "另一个角色"
        assert await service.save_config(other.character_id, config) == config


class BrokenCreateStore(SQLiteCharacterStore):
    """写表就失败：用来验证包会被挪回原处。"""

    async def create_character(self, character, now):
        """直接失败。
        """
        raise RuntimeError("写表失败")


async def test_failed_insert_moves_the_package_back(tmp_path):
    package = stage(tmp_path)

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = CharacterService(BrokenCreateStore(database), tmp_path / "characters")
        with pytest.raises(RuntimeError):
            await service.create_character(package)

        # 包回到了上传前的位置，角色根目录下没有留下孤儿目录。
        assert package.is_dir()
        assert list((tmp_path / "characters").iterdir()) == []


async def test_failed_move_restores_the_package(tmp_path, monkeypatch):
    package = stage(tmp_path)
    write_text = Path.write_text

    def fail_temporary(self, *args, **kwargs):
        # 目录已经挪进角色根目录，改清单那一步写临时文件时失败。
        if self.name == ".manifest.json.tmp":
            raise OSError("磁盘满了")
        return write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_temporary)

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        with pytest.raises(InvalidStateError):
            await service.create_character(package)

    assert package.is_dir()
    assert list((tmp_path / "characters").iterdir()) == []


async def test_failed_move_before_relocating_leaves_the_package(tmp_path):
    package = stage(tmp_path)
    # 用一个同名文件占住角色根目录：建目录那一步失败，包还没挪。
    (tmp_path / "characters").write_text("占位", encoding="utf-8")

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        with pytest.raises(InvalidStateError):
            await service.create_character(package)

    assert package.is_dir()
    assert (tmp_path / "characters").read_text(encoding="utf-8") == "占位"


async def test_invalid_or_missing_package_is_rejected(tmp_path):
    bad = build_package(tmp_path / "staging", "bad", skip=("manifest.json",))

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        with pytest.raises(InvalidInputError, match="pak.manifest.missing"):
            await service.create_character(bad)
        with pytest.raises(NotFoundError):
            await service.create_character(tmp_path / "nowhere")
        assert await service.list_characters() == []
