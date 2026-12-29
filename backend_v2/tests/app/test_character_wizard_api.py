"""通过 HTTP 走一遍创建角色的向导。"""

from httpx import ASGITransport, AsyncClient

from app.main import create_app
from features.character import CHARACTER_SCHEMA, build_character_service
from features.wizard import CharacterWizardService
from contracts.character import SELECTION_SECTIONS
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.character_package import ONE_PIXEL_PNG
from tests.support.app_container import stub_container


def open_client(tmp_path, service):
    """把服务挂到应用上，返回可以发请求的客户端。"""
    app = create_app()
    app.state.container = stub_container(
        character_service=service, character_wizard=CharacterWizardService(
            tmp_path / "drafts",
            find_character=service.find_character_by_name,
            create_character=service.create_character,
            check_package=service.check_package,
            preview_package=service.preview_package,
        ),
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_wizard_creates_a_character_that_can_chat(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        async with open_client(tmp_path, service) as client:
            schema = await client.get("/api/v1/character-wizard/schema")
            draft = await client.post("/api/v1/character-wizard/drafts")
            draft_id = draft.json()["draft_id"]

            await client.patch(
                f"/api/v1/character-wizard/drafts/{draft_id}",
                json={
                    "name": "小助手",
                    "user_appellation": "主人",
                    "sections": {
                        section: f"{section}的内容。" for section in SELECTION_SECTIONS
                    },
                    "system_prompt": "你是小助手。",
                },
            )
            for kind, name in (("background", "房间"), ("expression", "平静")):
                await client.post(
                    f"/api/v1/character-wizard/drafts/{draft_id}/assets",
                    data={"kind": kind, "name": name},
                    files={"file": ("a.png", ONE_PIXEL_PNG, "image/png")},
                )

            check = await client.post(f"/api/v1/character-wizard/drafts/{draft_id}/check")
            preview = await client.get(f"/api/v1/character-wizard/drafts/{draft_id}/preview")
            commit = await client.post(f"/api/v1/character-wizard/drafts/{draft_id}/commit")
            characters = await client.get("/api/v1/characters")

    assert schema.status_code == 200
    assert [step["id"] for step in schema.json()["steps"]][:2] == ["basic", "card"]
    assert set(preview.json()) == {"card", "system_prompt", "poses", "expressions", "backgrounds"}
    assert preview.json()["expressions"] == ["平静"]
    assert preview.json()["backgrounds"] == ["房间"]
    assert check.json() == {"ok": True, "issues": []}
    # 预览里是"模型会读到的东西"：称呼已替换、契约已追加。
    assert "## 输出格式（固定，不可编辑）" in preview.json()["system_prompt"]
    assert "{{ user_name }}" not in preview.json()["system_prompt"]
    assert commit.status_code == 201
    assert commit.json()["name"] == "小助手"
    # 创建完立刻出现在列表里——可以开对话。
    assert [item["character_id"] for item in characters.json()["items"]] == [
        commit.json()["character_id"]
    ]


async def test_commit_without_images_is_rejected(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        async with open_client(tmp_path, service) as client:
            draft = await client.post("/api/v1/character-wizard/drafts")
            response = await client.post(
                f"/api/v1/character-wizard/drafts/{draft.json()['draft_id']}/commit"
            )

    assert response.status_code == 422
    assert "pak.background.missing" in response.json()["detail"]


async def test_pose_groups_survive_reload_and_commit(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        async with open_client(tmp_path, service) as client:
            drafts = "/api/v1/character-wizard/drafts"
            draft = (await client.post(drafts)).json()
            url = f"{drafts}/{draft['draft_id']}"
            await client.patch(url, json={
                "name": "测试角色", "user_appellation": "朋友",
                "sections": dict.fromkeys(SELECTION_SECTIONS, "测试正文"),
                "poses": {"standing": "站姿", "sit": "坐姿"},
            })

            async def upload(kind, name, pose_id=None):
                data = {"kind": kind, "name": name}
                if pose_id:
                    data["pose_id"] = pose_id
                return await client.post(f"{url}/assets", data=data, files={"file": ("x.png", ONE_PIXEL_PNG)})

            assert (await upload("expression", "微笑", "missing")).status_code == 422
            await upload("background", "卧室")
            await upload("background", "书房")
            await upload("expression", "微笑")
            assert not (await client.post(f"{url}/check")).json()["ok"]
            await upload("expression", "微笑", "sit")
            await upload("expression", "微笑", "sit")
            assert not (await client.post(f"{url}/check")).json()["ok"]
            images = (await client.get(url)).json()["expressions"]
            assert [item["pose_id"] for item in images] == ["standing", "sit", "sit"]
            assert (await client.patch(url, json={"poses": {"standing": "站姿"}})).status_code == 422
            await client.patch(url, json={"asset_names": {images[-1]["asset_id"]: "开心"}})
            assert (await client.post(f"{url}/check")).json()["ok"]
            preview = (await client.get(f"{url}/preview")).json()
            assert preview["poses"] == ["站姿", "坐姿"]
            assert preview["expressions"] == ["微笑", "开心"]
            assert preview["backgrounds"] == ["卧室", "书房"]
            result = (await client.post(f"{url}/commit")).json()
            assets = (await client.get(f"/api/v1/characters/{result['character_id']}/assets")).json()
            assert len(assets["assets"]) == 3
            assert len({item["expression_id"] for item in assets["assets"]}) == 2


async def test_outfit_defaults_and_shared_pose_names(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CHARACTER_SCHEMA,))
        service = build_character_service(database, tmp_path / "characters")
        async with open_client(tmp_path, service) as client:
            drafts = "/api/v1/character-wizard/drafts"
            draft = (await client.post(drafts)).json()
            url = f"{drafts}/{draft['draft_id']}"
            owners = {"a": "coat", "b": "dress", "c": "dress"}
            assert (await client.patch(url, json={
                "name": "测试换装", "user_appellation": "朋友",
                "sections": dict.fromkeys(SELECTION_SECTIONS, "测试正文"),
                "outfits": {"coat": "外套", "dress": "裙子"},
                "poses": {"a": "站姿", "b": "站姿", "c": "坐姿"},
                "pose_outfits": owners,
            })).status_code == 200
            assert (await client.get(url)).json()["pose_outfits"] == owners
            for pose in (None, "c", "b", "a"):
                data = {"kind": "background", "name": "卧室"}
                if pose:
                    data = {"kind": "expression", "name": "微笑", "pose_id": pose}
                response = await client.post(f"{url}/assets", data=data, files={"file": ("x.png", ONE_PIXEL_PNG)})
                assert response.is_success
            for patch in ({"outfits": {}}, {"outfits": {"coat": "外套"}},
                          {"pose_outfits": {**owners, "b": "coat"}}):
                assert (await client.patch(url, json=patch)).status_code == 422
            await client.patch(url, json={"poses": dict.fromkeys(owners, "站姿")})
            assert not (await client.post(f"{url}/check")).json()["ok"]
            await client.patch(url, json={"poses": {"a": "站姿", "b": "站姿", "c": "坐姿"}})
            result = (await client.post(f"{url}/commit")).json()
            assets = (await client.get(f"/api/v1/characters/{result['character_id']}/assets")).json()
            assert assets["default_outfit_id"] == "coat"
            assert [item["default_pose_id"] for item in assets["outfits"]] == ["a", "a"]
            assert {(item["outfit_id"], item["pose_id"]) for item in assets["assets"]} == {
                ("coat", "a"), ("dress", "a"), ("dress", "c"),
            }
