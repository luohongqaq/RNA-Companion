"""通过服务读角色卡、提示词和图片。"""

from contextlib import asynccontextmanager

import pytest

from contracts.character import AssetKind, PromptKind
from features.character import CHARACTER_SCHEMA, build_character_service
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.errors import NotFoundError
from tests.support.character_package import (
    EXPRESSION_FILE,
    ONE_PIXEL_PNG,
    SYSTEM_PROMPT,
    build_package,
    default_manifest,
)


@asynccontextmanager
async def open_service(tmp_path):
    """建库、登记一个角色，交出角色服务和它的标识。"""
    package = build_package(tmp_path / "staging", "draft")
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        character = await service.create_character(package)
        yield service, character.character_id


async def test_visual_names_are_stripped_before_leaving_the_module(tmp_path):
    manifest = default_manifest("draft")
    manifest["expression"]["poses"]["standing"]["name"] = " 正面自然站姿 "
    package = build_package(tmp_path / "staging", "draft", manifest=manifest)

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        character = await service.create_character(package)
        visuals = await service.get_visuals(character.character_id)

    # 模型的输出和清单查重都按去空格后的名字比，给出去的名单也必须是去过的。
    assert [option.name for option in visuals.poses] == ["正面自然站姿"]


async def test_card_and_prompt_are_read_from_the_package(tmp_path):
    async with open_service(tmp_path) as (service, character_id):
        card = await service.get_card(character_id)
        prompt = await service.get_prompt(character_id, PromptKind.SYSTEM)

    # 角色卡是原文：称呼占位符留给生成链路去替换。
    assert "{{ user_name }}" in card
    assert "## 身份" in card
    assert prompt == SYSTEM_PROMPT


async def test_image_is_read_as_bytes(tmp_path):
    async with open_service(tmp_path) as (service, character_id):
        content = await service.get_image(
            character_id, AssetKind.EXPRESSION, "default/standing/neutral.png"
        )

    assert content == ONE_PIXEL_PNG
    assert EXPRESSION_FILE.endswith("neutral.png")


async def test_unknown_character_is_not_found(tmp_path):
    async with open_service(tmp_path) as (service, _):
        with pytest.raises(NotFoundError):
            await service.get_character("missing")


async def test_asset_path_cannot_escape_the_character_directory(tmp_path):
    async with open_service(tmp_path) as (service, character_id):
        # 文件名来自 URL：带 .. 的路径必须被当成"不存在"，而不是去读目录外的文件。
        with pytest.raises(NotFoundError):
            await service.get_image(character_id, AssetKind.BACKGROUND, "../secret.png")
