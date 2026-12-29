"""通过 HTTP 验证模型设置的读取与更新契约。"""

from hashlib import sha256

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from features.settings import build_settings_service
from tests.support.app_container import stub_container


URL = "/api/v1/model-settings"


def client_for(tmp_path, raw: bytes) -> AsyncClient:
    """构造一个不跑 lifespan 的客户端，并注入指向临时文件的设置服务。

    Args:
        tmp_path: 临时目录。
        raw: 要写入 .env 的原始字节。

    Returns:
        指向该应用的异步客户端。
    """
    env_path = tmp_path / ".env"
    env_path.write_bytes(raw)
    app = create_app()
    # ASGITransport 不执行 lifespan，这里直接补齐路由需要的状态。
    app.state.container = stub_container(settings_service=build_settings_service(env_path))
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_get_returns_view_without_the_secret(tmp_path):
    raw = b"RNA_REPLY_MODEL=file-model\nRNA_REPLY_API_KEY=placeholder\n"
    async with client_for(tmp_path, raw) as client:
        response = await client.get(URL + "/reply")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["model"] == body["effective_model"] == "file-model"
    assert body["api_key_configured"] is True
    assert body["version"] == sha256(raw).hexdigest()
    assert "placeholder" not in response.text


async def test_patch_writes_and_reports_restart(tmp_path):
    env_path = tmp_path / ".env"
    async with client_for(tmp_path, b"RNA_REPLY_MODEL=before\n") as client:
        before = (await client.get(URL + "/reply")).json()
        response = await client.patch(
            URL + "/reply", json={"version": before["version"], "model": "after"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["model"] == body["effective_model"] == "after"
    assert body["restart_required"] is True
    assert body["version"] != before["version"]
    assert "RNA_REPLY_MODEL='after'" in env_path.read_text(encoding="utf-8")


async def test_stale_version_returns_conflict(tmp_path):
    async with client_for(tmp_path, b"RNA_REPLY_MODEL=before\n") as client:
        version = (await client.get(URL + "/reply")).json()["version"]
        assert (await client.patch(URL + "/reply", json={"version": version, "model": "one"})).status_code == 200
        response = await client.patch(URL + "/reply", json={"version": version, "model": "two"})

    assert response.status_code == 409
    assert response.json()["code"] == "invalid_state"


@pytest.mark.parametrize("payload", [{"base_url": None}, {"model": None}])
async def test_null_address_or_model_is_rejected(tmp_path, payload):
    async with client_for(tmp_path, b"RNA_REPLY_MODEL=before\n") as client:
        version = (await client.get(URL + "/reply")).json()["version"]
        response = await client.patch(URL + "/reply", json={"version": version, **payload})

    assert response.status_code == 422
    assert response.json()["code"] == "invalid_input"


async def test_clearing_the_key_keeps_the_line(tmp_path):
    env_path = tmp_path / ".env"
    async with client_for(tmp_path, b"RNA_REPLY_API_KEY=placeholder\n") as client:
        version = (await client.get(URL + "/reply")).json()["version"]
        response = await client.patch(URL + "/reply", json={"version": version, "api_key": None})

    assert response.status_code == 200
    assert response.json()["api_key_configured"] is False
    assert "RNA_REPLY_API_KEY=''" in env_path.read_text(encoding="utf-8")


async def test_unknown_purpose_is_rejected(tmp_path):
    async with client_for(tmp_path, b"") as client:
        assert (await client.get(URL + "/unknown")).status_code == 422


async def test_unknown_field_is_rejected(tmp_path):
    async with client_for(tmp_path, b"") as client:
        version = (await client.get(URL + "/reply")).json()["version"]
        response = await client.patch(URL + "/reply", json={"version": version, "other": "x"})

    assert response.status_code == 422

async def test_key_set_omit_clear_round_trip(tmp_path):
    secret = "settings-round-trip-placeholder"
    async with client_for(tmp_path, b"") as client:
        path = URL + "/reply"
        initial = await client.get(path)
        version = initial.json()["version"]
        for change, configured in (
            ({"api_key": secret}, True),
            ({"model": "updated"}, True),
            ({"api_key": None}, False),
        ):
            response = await client.patch(path, json={"version": version, **change})
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert secret not in response.text
            assert set(response.json()) == set(initial.json())
            assert response.json()["api_key_configured"] is configured
            assert (secret in (tmp_path / ".env").read_text(encoding="utf-8")) is configured
            version = response.json()["version"]
