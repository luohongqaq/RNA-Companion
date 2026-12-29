"""容器的两件事：模型配置从哪读，派发器什么时候启动。"""

import pytest
from pydantic import ValidationError

from app.config import RuntimeSettings
from app.container import build_container
from features.reply import ReplyConfig


async def test_stub_mode_starts_the_dispatcher(tmp_path, monkeypatch):
    monkeypatch.setenv("RNA_V2_REPLY_STUB", "1")
    container = build_container(RuntimeSettings(data_root=tmp_path, _env_file=None))
    try:
        await container.start()
        assert container.reply_job_runner is not None
    finally:
        await container.stop()


async def test_without_stub_or_key_does_not_start_dispatcher(tmp_path, monkeypatch):
    monkeypatch.delenv("RNA_V2_REPLY_STUB", raising=False)
    monkeypatch.delenv("RNA_REPLY_API_KEY", raising=False)
    container = build_container(RuntimeSettings(data_root=tmp_path, _env_file=None))

    try:
        await container.start()
        assert container.reply_job_runner is None
    finally:
        await container.stop()


async def test_configured_model_starts_the_dispatcher(tmp_path, monkeypatch):
    monkeypatch.setenv("RNA_REPLY_API_KEY", "sk-test")
    monkeypatch.setenv("RNA_REPLY_MODEL", "deepseek-chat")
    settings = RuntimeSettings(data_root=tmp_path, _env_file=None)

    container = build_container(settings)

    try:
        await container.start()
        assert container.reply_job_runner is not None
    finally:
        await container.stop()


async def test_memory_defaults_on_but_waits_for_keys(tmp_path, monkeypatch):
    monkeypatch.delenv("RNA_V2_MEMORY_ENABLED", raising=False)
    monkeypatch.delenv("RNA_REPLY_API_KEY", raising=False)
    monkeypatch.delenv("RNA_V2_REPLY_STUB", raising=False)
    container = build_container(RuntimeSettings(data_root=tmp_path, _env_file=None))

    try:
        await container.start()
        assert container.options.configs["memory"].enabled
        assert container.memory_production_service is None
        assert container.memory_runtime is None
    finally:
        await container.stop()


async def test_memory_without_compaction_pauses(tmp_path, monkeypatch):
    # 没有摘要服务时不能把"接不上"当成"这一窗暂时没有摘要"。
    monkeypatch.setenv("RNA_V2_MEMORY_ENABLED", "1")
    monkeypatch.delenv("RNA_REPLY_API_KEY", raising=False)
    monkeypatch.delenv("RNA_V2_REPLY_STUB", raising=False)
    container = build_container(RuntimeSettings(data_root=tmp_path, _env_file=None))

    try:
        await container.start()
        assert container.memory_runtime is None
    finally:
        await container.stop()


async def test_memory_requires_review_key_before_starting_workers(tmp_path, monkeypatch):
    monkeypatch.setenv("RNA_V2_MEMORY_ENABLED", "1")
    monkeypatch.setenv("RNA_REPLY_API_KEY", "sk-test")
    monkeypatch.setenv("RNA_REVIEW_API_KEY", "  ")
    container = build_container(RuntimeSettings(data_root=tmp_path, _env_file=None))
    try:
        await container.start()
        assert container.reply_job_runner is not None
        assert container.memory_runtime is None
    finally:
        await container.stop()


async def test_memory_starts_once_compaction_is_ready(tmp_path, monkeypatch):
    monkeypatch.setenv("RNA_V2_MEMORY_ENABLED", "1")
    monkeypatch.setenv("RNA_REPLY_API_KEY", "sk-test")
    monkeypatch.setenv("RNA_REVIEW_API_KEY", "sk-review-test")
    container = build_container(RuntimeSettings(data_root=tmp_path, _env_file=None))

    try:
        await container.start()
        assert container.memory_production_service is not None
        assert container.memory_runtime is not None
        service = container.memory_production_service
        assert service._notify is not None
    finally:
        await container.stop()
    assert service._notify is None


def test_reply_uses_low_thinking_by_default():
    config = ReplyConfig(_env_file=None)

    # GLM 这类模型必须开思考：默认给低强度，而不是关掉。
    assert config.reasoning_effort == "low"


def test_blank_passes_through_as_off(monkeypatch):
    monkeypatch.setenv("RNA_REPLY_REASONING_EFFORT", "off")

    config = ReplyConfig(_env_file=None)

    assert config.reasoning_effort is None


def test_reply_model_reads_the_unprefixed_environment(monkeypatch):
    # 设置页写的是 RNA_REPLY_*，没有 RNA_V2_ 前缀。
    monkeypatch.setenv("RNA_REPLY_MODEL", "custom-model")

    settings = RuntimeSettings(data_root="memory_record/database", _env_file=None)
    config = ReplyConfig(_env_file=None)

    assert config.model == "custom-model"
    # 地址和密钥留在根配置，三个包共用同一条连接。
    assert settings.reply_base_url


def test_reply_config_rejects_a_blank_model(monkeypatch):
    monkeypatch.setenv("RNA_REPLY_MODEL", "")

    with pytest.raises(ValidationError, match="RNA_REPLY_MODEL"):
        ReplyConfig(_env_file=None)


@pytest.mark.parametrize(("key", "value"), [
    ("RNA_V2_REPLY_TIMEOUT_SECONDS", "-1"),
    ("RNA_REPLY_MAX_OUTPUT_TOKENS", "0"),
    ("RNA_REPLY_MAX_OUTPUT_TOKENS", "20001"),
])
def test_reply_config_rejects_out_of_range_values(monkeypatch, key, value):
    monkeypatch.setenv(key, value)

    with pytest.raises(ValidationError):
        ReplyConfig(_env_file=None)
