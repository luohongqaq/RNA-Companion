"""验证按版本写入、字段三态、原子替换与取消保护。"""

import asyncio
import threading
from codecs import BOM_UTF8
from hashlib import sha256

import pytest

from contracts.settings import ModelSettingsUpdate, SettingsView, UNSET
from features.settings import build_settings_service
from features.settings.settings_store_dotenv import DotenvSettingsStore
from shared.errors import InvalidInputError, InvalidStateError


def _text(tmp_path) -> str:
    """读出配置文件的当前文本。"""
    return (tmp_path / ".env").read_text(encoding="utf-8-sig")


async def test_omitted_fields_keep_their_saved_values(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("RNA_REPLY_MODEL=before\nRNA_REPLY_BASE_URL=https://keep.example/v1\n", encoding="utf-8")
    service = build_settings_service(env_path)

    view = await service.update("reply", ModelSettingsUpdate(version=service.get("reply").version, model="after"))

    assert view.model == "after"
    assert view.base_url == "https://keep.example/v1"
    assert "RNA_REPLY_BASE_URL=https://keep.example/v1" in _text(tmp_path)


async def test_explicit_none_clears_only_the_api_key(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("RNA_REPLY_API_KEY=placeholder\nRNA_REPLY_MODEL=keep\n", encoding="utf-8")
    service = build_settings_service(env_path)
    assert service.get("reply").api_key_configured is True

    view = await service.update("reply", ModelSettingsUpdate(version=service.get("reply").version, api_key=None))

    assert view.api_key_configured is False
    text = _text(tmp_path)
    assert "RNA_REPLY_API_KEY=''" in text
    assert "RNA_REPLY_MODEL=keep" in text


def test_explicit_none_for_address_or_model_is_rejected():
    for field in ("base_url", "model"):
        with pytest.raises(InvalidInputError, match="不能为空"):
            ModelSettingsUpdate(**{"version": "a" * 64, field: None})


def test_update_without_any_field_is_rejected():
    with pytest.raises(InvalidInputError, match="至少提供一个"):
        ModelSettingsUpdate(version="a" * 64)


async def test_stale_version_is_rejected_without_touching_the_file(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("RNA_REPLY_MODEL=before\n", encoding="utf-8")
    service = build_settings_service(env_path)
    stale = service.get("reply").version
    await service.update("reply", ModelSettingsUpdate(version=stale, model="someone-else"))

    with pytest.raises(InvalidStateError, match="已被修改"):
        await service.update("reply", ModelSettingsUpdate(version=stale, model="mine"))

    assert "RNA_REPLY_MODEL='someone-else'" in _text(tmp_path)


@pytest.mark.parametrize("value", ["http://u:p@example.com/v1", "ftp://example.com", "http://example.com:0", ""])
def test_invalid_base_url_is_rejected(value):
    with pytest.raises(InvalidInputError):
        ModelSettingsUpdate(version="a" * 64, base_url=value)


def test_control_characters_and_overlong_values_are_rejected():
    with pytest.raises(InvalidInputError, match="无效字符"):
        ModelSettingsUpdate(version="a" * 64, model="bad" + chr(10) + "line")
    with pytest.raises(InvalidInputError, match="无效字符"):
        ModelSettingsUpdate(version="a" * 64, model="x" * 4097)


async def test_write_keeps_comments_order_and_unrelated_keys(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "# 顶部注释\nOTHER=keep\nRNA_REPLY_MODEL=old\n# 中间注释\nDEFAULT_MODEL=other\n",
        encoding="utf-8",
    )
    service = build_settings_service(env_path)

    await service.update("reply", ModelSettingsUpdate(version=service.get("reply").version, model="new"))

    text = _text(tmp_path)
    assert text.startswith("# 顶部注释\n")
    assert "OTHER=keep\n" in text
    assert "# 中间注释\n" in text
    assert text.index("RNA_REPLY_MODEL") < text.index("DEFAULT_MODEL")
    assert "RNA_REPLY_MODEL='new'" in text


async def test_write_preserves_bom_and_reports_restart(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_bytes(BOM_UTF8 + b"RNA_REPLY_MODEL=before\n")
    service = build_settings_service(env_path)

    view = await service.update("reply", ModelSettingsUpdate(version=service.get("reply").version, model="after"))

    raw = (tmp_path / ".env").read_bytes()
    assert raw.startswith(BOM_UTF8)
    assert view.restart_required is True
    assert view.version == sha256(raw).hexdigest()


async def test_new_key_is_appended(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("OTHER=keep\n", encoding="utf-8")
    service = build_settings_service(env_path)

    await service.update("default", ModelSettingsUpdate(version=service.get("default").version, model="added"))

    text = _text(tmp_path)
    assert "OTHER=keep\n" in text
    assert "DEFAULT_MODEL='added'" in text


async def test_failed_replace_keeps_the_file_and_leaves_no_temporary(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_text("RNA_REPLY_MODEL=before\n", encoding="utf-8")
    service = build_settings_service(env_path)

    def fail_replace(source, target):
        raise OSError("test failure")

    monkeypatch.setattr("features.settings.settings_store_dotenv.os.replace", fail_replace)
    with pytest.raises(InvalidStateError, match="无法保存"):
        await service.update("reply", ModelSettingsUpdate(version=service.get("reply").version, model="after"))

    assert _text(tmp_path) == "RNA_REPLY_MODEL=before\n"
    assert list(tmp_path.glob(".settings-*")) == []


async def test_cancelled_write_finishes_before_releasing_the_lock(tmp_path, monkeypatch):
    """取消后不能提前放锁：否则下一个请求会读到旧版本并通过校验。"""
    env_path = tmp_path / ".env"
    env_path.write_text("RNA_REPLY_MODEL=before\n", encoding="utf-8")
    service = build_settings_service(env_path)
    stale = service.get("reply").version

    entered, release = threading.Event(), threading.Event()
    real_replace = DotenvSettingsStore._replace_file

    def blocking_replace(self, data):
        entered.set()
        release.wait(5)
        real_replace(self, data)

    monkeypatch.setattr(DotenvSettingsStore, "_replace_file", blocking_replace)
    task = asyncio.create_task(service.update("reply", ModelSettingsUpdate(version=stale, model="one")))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.setattr(DotenvSettingsStore, "_replace_file", real_replace)

    # 被取消的那次已经写进文件，所以旧版本必须失效。
    with pytest.raises(InvalidStateError, match="已被修改"):
        await service.update("reply", ModelSettingsUpdate(version=stale, model="two"))
    assert "RNA_REPLY_MODEL='one'" in _text(tmp_path)


async def test_update_and_view_keep_secret_out_of_repr(tmp_path):
    service = build_settings_service(tmp_path / ".env")
    secret = "contract-test-placeholder"
    update = ModelSettingsUpdate(version=service.get("reply").version, api_key=secret)
    assert update.base_url is UNSET and update.model is UNSET
    assert secret not in repr(update)
    view = await service.update("reply", update)
    assert isinstance(view, SettingsView)
    assert view.api_key_configured and not hasattr(view, "api_key")
    assert secret not in repr(view)
