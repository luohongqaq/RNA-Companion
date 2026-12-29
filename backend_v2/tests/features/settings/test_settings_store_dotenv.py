"""用临时文件验证 dotenv 读取及保存值的投影。"""

from codecs import BOM_UTF8
from hashlib import sha256

import pytest

from features.settings import build_settings_service
from features.settings.settings_store_dotenv import DotenvSettingsStore
from shared.errors import InvalidStateError


def test_reads_saved_values_for_each_purpose(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "rna_reply_model=reply-saved\n"
        "RNA_REPLY_BASE_URL=https://reply.example/v1\n"
        "RNA_REPLY_API_KEY='test-placeholder'\n"
        "DEFAULT_MODEL=default-saved\n"
        "DEFAULT_BASE_URL=https://default.example/v1\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RNA_REPLY_MODEL", "reply-from-process")
    monkeypatch.setenv("DEFAULT_API_KEY", "not-in-file")

    values, version = DotenvSettingsStore(env_path).read()
    service = build_settings_service(env_path)
    reply = service.get("reply")
    default = service.get("default")

    assert values["RNA_REPLY_MODEL"] == "reply-saved"
    assert values["RNA_REPLY_API_KEY"] == "test-placeholder"
    assert "DEFAULT_API_KEY" not in values
    assert (reply.base_url, reply.model) == ("https://reply.example/v1", "reply-saved")
    assert reply.api_key_configured is True
    assert "test-placeholder" not in repr(reply)
    assert (default.base_url, default.model) == ("https://default.example/v1", "default-saved")
    assert default.api_key_configured is False
    assert reply.version == default.version == version


def test_missing_file_uses_defaults(tmp_path):
    env_path = tmp_path / ".env"
    service = build_settings_service(env_path)

    reply = service.get("reply")
    default = service.get("default")

    assert (reply.base_url, reply.model) == ("https://open.bigmodel.cn/api/paas/v4", "glm-5.3-flashx")
    assert (default.base_url, default.model) == ("https://api.deepseek.com", "deepseek-chat")
    assert reply.api_key_configured is False
    assert default.api_key_configured is False
    assert DotenvSettingsStore(env_path).read() == ({}, sha256(b"").hexdigest())
    assert reply.version == default.version == sha256(b"").hexdigest()


def test_version_uses_original_bytes_and_reads_bom(tmp_path):
    env_path = tmp_path / ".env"
    raw = BOM_UTF8 + b"RNA_REPLY_MODEL=reply-saved\r\n"
    env_path.write_bytes(raw)
    store = DotenvSettingsStore(env_path)
    before, before_version = store.read()
    updated = raw + b"# comment only\r\n"
    env_path.write_bytes(updated)
    after, after_version = store.read()

    assert before == after == {"RNA_REPLY_MODEL": "reply-saved"}
    assert before_version == sha256(raw).hexdigest()
    assert after_version == sha256(updated).hexdigest()
    assert before_version != after_version


def test_bare_field_uses_default_and_explicit_empty_value_is_preserved(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "RNA_REPLY_BASE_URL=https://obsolete.example/v1\n"
        "RNA_REPLY_BASE_URL\n"
        "RNA_REPLY_MODEL=\n",
        encoding="utf-8",
    )

    values, _ = DotenvSettingsStore(env_path).read()
    saved = build_settings_service(env_path).get("reply")

    assert values == {"RNA_REPLY_BASE_URL": None, "RNA_REPLY_MODEL": ""}
    assert saved.base_url == "https://open.bigmodel.cn/api/paas/v4"
    assert saved.model == ""


@pytest.mark.parametrize("raw", [b"RNA_REPLY_MODEL='unterminated\n", b"\xff"])
def test_unreadable_setting_uses_public_error(tmp_path, raw):
    env_path = tmp_path / ".env"
    env_path.write_bytes(raw)

    with pytest.raises(InvalidStateError, match="无法读取模型配置文件"):
        DotenvSettingsStore(env_path).read()
