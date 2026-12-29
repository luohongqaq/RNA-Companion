"""验证模型设置视图的环境覆盖、密钥状态和重启提示。"""

from hashlib import sha256

from contracts.settings import SettingsView
from features.settings import build_settings_service


def test_view_projects_saved_and_effective_values_without_credentials(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    raw = (
        b"RNA_REPLY_BASE_URL=https://saved.example/v1\n"
        b"RNA_REPLY_MODEL=file-reply\n"
        b"RNA_REPLY_API_KEY=file-placeholder\n"
        b"DEFAULT_MODEL=file-default\n"
    )
    env_path.write_bytes(raw)
    monkeypatch.setenv("rna_reply_base_url", "https://process.example/v1")
    monkeypatch.setenv("RNA_REPLY_MODEL", "process-reply")
    monkeypatch.setenv("RNA_REPLY_API_KEY", "process-placeholder")

    service = build_settings_service(env_path)

    assert service.get("reply") == SettingsView(
        base_url="https://saved.example/v1",
        model="file-reply",
        api_key_configured=True,
        effective_base_url="https://process.example/v1",
        effective_model="process-reply",
        effective_api_key_configured=True,
        overridden_fields=("base_url", "model", "api_key"),
        restart_required=False,
        version=sha256(raw).hexdigest(),
    )
    default = service.get("default")
    assert default.model == default.effective_model == "file-default"
    assert default.overridden_fields == ()
    assert default.api_key_configured is default.effective_api_key_configured is False


def test_comment_change_only_changes_version(tmp_path):
    env_path = tmp_path / ".env"
    raw = b"RNA_REPLY_MODEL=file-reply\n"
    env_path.write_bytes(raw)
    service = build_settings_service(env_path)
    before = service.get("reply")

    env_path.write_bytes(raw + b"# comment only\n")
    after = service.get("reply")

    assert before.version != after.version
    assert before.effective_model == after.effective_model
    assert after.restart_required is False


def test_restart_compares_with_startup_effective_values(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_bytes(b"RNA_REPLY_MODEL=file-before\nDEFAULT_MODEL=default-before\n")
    monkeypatch.setenv("RNA_REPLY_MODEL", "process-startup")
    service = build_settings_service(env_path)

    env_path.write_bytes(b"RNA_REPLY_MODEL=file-after\nDEFAULT_MODEL=default-after\n")
    reply = service.get("reply")
    assert reply.model == "file-after"
    assert reply.effective_model == "process-startup"
    assert reply.restart_required is False
    assert service.get("default").restart_required is True

    monkeypatch.delenv("RNA_REPLY_MODEL")
    reply = service.get("reply")
    assert reply.effective_model == "file-after"
    assert reply.restart_required is True
    assert build_settings_service(env_path).get("reply").restart_required is False


def test_changed_or_empty_environment_key_updates_restart_status(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_bytes(b"RNA_REPLY_API_KEY=file-placeholder\n")
    service = build_settings_service(env_path)

    monkeypatch.setenv("RNA_REPLY_API_KEY", "file-placeholder")
    assert service.get("reply").restart_required is False

    monkeypatch.setenv("RNA_REPLY_API_KEY", "new-placeholder")
    changed = service.get("reply")
    assert changed.api_key_configured is changed.effective_api_key_configured is True
    assert changed.overridden_fields == ("api_key",)
    assert changed.restart_required is True

    monkeypatch.setenv("RNA_REPLY_API_KEY", "")
    empty = service.get("reply")
    assert empty.api_key_configured is True
    assert empty.effective_api_key_configured is False
    assert empty.restart_required is True


def test_saved_key_is_redacted_and_still_compares_by_value():
    from features.settings.domain.connection_rules import SavedApiKey, SavedSettings

    saved = SavedSettings("url", "model", SavedApiKey("test-credential"), "1")
    assert "test-credential" not in repr(saved)
    assert "test-credential" not in str(saved.api_key)
    assert saved.same_connection(SavedSettings("url", "model", SavedApiKey("test-credential"), "2"))
    assert not saved.same_connection(SavedSettings("url", "model", SavedApiKey("other"), "1"))
