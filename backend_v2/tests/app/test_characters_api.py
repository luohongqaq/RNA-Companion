"""通过 HTTP 读角色列表、配置和资源。"""

import json
from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient

from app.main import create_app
from features.character import CHARACTER_SCHEMA, build_character_service
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.character_package import ONE_PIXEL_PNG, build_package, default_manifest
from tests.support.app_container import stub_container


@asynccontextmanager
async def open_client(tmp_path, name="测试角色", package_name="draft"):
    """建库、登记一个角色，交出客户端和这个角色。"""
    manifest = default_manifest(package_name)
    manifest["name"] = name
    package = build_package(tmp_path / "staging", package_name, manifest=manifest)
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        character = await service.create_character(package)
        app = create_app()
        app.state.container = stub_container(character_service=service)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, character


async def test_list_detail_and_resources(tmp_path):
    async with open_client(tmp_path) as (client, character):
        listing = await client.get("/api/v1/characters")
        detail = await client.get(f"/api/v1/characters/{character.character_id}")
        card = await client.get(f"/api/v1/characters/{character.character_id}/card")
        prompt = await client.get(f"/api/v1/characters/{character.character_id}/prompts/system")
        asset = await client.get(
            f"/api/v1/characters/{character.character_id}"
            "/assets/expression/default/standing/neutral.png"
        )

    assert listing.json()["items"] == [{
        "character_id": character.character_id,
        "name": "测试角色",
        "user_appellation": "你",
    }]
    assert detail.json()["resource_path"] == character.character_id
    assert "## 身份" in card.json()["content"]
    assert prompt.json()["kind"] == "system"
    assert asset.headers["content-type"] == "image/png"
    assert asset.content == ONE_PIXEL_PNG


async def test_config_round_trip_updates_all_three_files(tmp_path):
    async with open_client(tmp_path) as (client, character):
        current = await client.get(f"/api/v1/characters/{character.character_id}/config")
        config = current.json()["config"]
        config["manifest"]["name"] = "改名后的角色"
        config["card"] = config["card"].replace("你是测试角色", "你是改名后的角色")
        config["system_prompt"] = "你是改名后的角色。\n"
        updated = await client.put(
            f"/api/v1/characters/{character.character_id}/config", json={"config": config},
        )
        detail = await client.get(f"/api/v1/characters/{character.character_id}")
        card = await client.get(f"/api/v1/characters/{character.character_id}/card")
        prompt = await client.get(f"/api/v1/characters/{character.character_id}/prompts/system")

    assert current.status_code == 200
    assert set(config) == {"manifest", "card", "system_prompt"}
    assert updated.status_code == 200
    assert detail.json()["name"] == "改名后的角色"
    # 三份文件都真的换了：配置接口写的是文件，不是只改库。
    assert "改名后的角色" in card.json()["content"]
    assert prompt.json()["content"] == "你是改名后的角色。\n"
    on_disk = json.loads(
        (tmp_path / "characters" / character.character_id / "manifest.json").read_text(encoding="utf-8")
    )
    assert on_disk["name"] == "改名后的角色"


async def test_invalid_config_is_rejected_and_files_are_untouched(tmp_path):
    async with open_client(tmp_path) as (client, character):
        package = tmp_path / "characters" / character.character_id
        before = {
            name: (package / name).read_text(encoding="utf-8")
            for name in ("manifest.json", "角色卡.md", "系统提示词.md")
        }
        config = (await client.get(f"/api/v1/characters/{character.character_id}/config")).json()["config"]
        # 角色卡少一节：校验的是"新状态"，所以这一份也要拦下来。
        config["card"] = config["card"].replace("## 核心品格", "## 性格")
        response = await client.put(
            f"/api/v1/characters/{character.character_id}/config", json={"config": config},
        )

    assert response.status_code == 422
    assert "pak.card.section_missing" in response.json()["detail"]
    for name, text in before.items():
        assert (package / name).read_text(encoding="utf-8") == text


async def test_unknown_character_returns_404(tmp_path):
    async with open_client(tmp_path) as (client, _):
        response = await client.get("/api/v1/characters/missing")

    assert response.status_code == 404


async def test_asset_path_traversal_returns_404(tmp_path):
    async with open_client(tmp_path) as (client, character):
        # 用编码的点，避免客户端先把 .. 归一化掉；服务端仍要拒绝。
        response = await client.get(
            f"/api/v1/characters/{character.character_id}/assets/background/%2E%2E/secret.png"
        )

    assert response.status_code == 404


async def test_rendered_card_and_visual_options(tmp_path):
    async with open_client(tmp_path) as (client, character):
        raw = await client.get(f"/api/v1/characters/{character.character_id}/card")
        rendered = await client.get(
            f"/api/v1/characters/{character.character_id}/card/rendered"
        )
        options = await client.get(f"/api/v1/characters/{character.character_id}/assets")

    # 原文保留占位符，渲染后替换掉：编辑器和模型拿到的是不同两份。
    assert "{{ user_name }}" in raw.json()["content"]
    assert "{{ user_name }}" not in rendered.json()["content"]
    assert "你" in rendered.json()["content"]

    body = options.json()
    assert all("file" not in item for item in body["backgrounds"] + body["assets"])
    assert body["default_background_id"] == "bedroom"
    assert body["backgrounds"][0]["name"] == "卧室"
    assert body["backgrounds"][0]["url"] == (
        f"/api/v1/characters/{character.character_id}/assets/background/bedroom.png"
    )
    assert body["poses"] == [
        {"option_id": "standing", "name": "正面自然站姿", "description": "身体正对画面"}
    ]
    assert body["expressions"] == [
        {"option_id": "neutral", "name": "平静", "description": ""}
    ]
    assert body["default_outfit_id"] == "default"
    assert body["assets"][0]["url"] == (
        f"/api/v1/characters/{character.character_id}"
        "/assets/expression/default/standing/neutral.png"
    )