"""验证进程共享配置和显式构造的独立配置。"""

import pytest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

import server
from app import main
from app.config import RuntimeSettings, Settings, settings
from features.context_compaction import CompactionConfig


def test_dispatch_polling_interval_accepts_existing_environment(monkeypatch):
    monkeypatch.delenv("RNA_V2_DISPATCH_POLLING_INTERVAL", raising=False)
    monkeypatch.setenv("RNA_V2_DISPATCH_SCAN_INTERVAL", "4")
    assert RuntimeSettings(_env_file=None).dispatch_polling_interval == 4
    monkeypatch.setenv("RNA_V2_DISPATCH_POLLING_INTERVAL", "3")
    assert RuntimeSettings(_env_file=None).dispatch_polling_interval == 3


def test_settings_constructor_returns_process_instance(monkeypatch):
    process_port = settings.port
    other_port = 8767 if process_port == 8766 else 8766
    monkeypatch.setenv("RNA_V2_PORT", str(other_port))

    assert Settings() is settings is server.settings is main.settings
    assert Settings().port == process_port
    assert RuntimeSettings().port == other_port


def test_explicit_config_is_separate_from_process_instance(tmp_path):
    separate = RuntimeSettings(data_root=tmp_path)

    assert separate is not Settings()
    assert separate.data_dir == tmp_path.resolve()
    with pytest.raises(TypeError):
        Settings(data_root=tmp_path)


def test_copying_runtime_settings_does_not_change_process_instance(tmp_path):
    process_data_dir = settings.data_dir

    copy = Settings().model_copy(update={"data_root": tmp_path})

    assert copy is not settings
    assert copy.data_dir == tmp_path.resolve()
    assert Settings().data_dir == process_data_dir


@pytest.mark.parametrize(("suffix", "field", "legacy", "current"), [
    ("MODEL", "model", "legacy-model", "current-model"),
    ("TIMEOUT_SECONDS", "timeout_seconds", 25.0, 40.0),
    ("MAX_OUTPUT_TOKENS", "max_output_tokens", 1000, 2000),
    ("REASONING_EFFORT", "reasoning_effort", "low", "high"),
])
def test_compaction_settings_prefer_the_new_env_name(monkeypatch, suffix, field, legacy, current):
    current_key = f"RNA_V2_HANDOFF_COMPACTION_{suffix}"
    monkeypatch.delenv(current_key, raising=False)
    monkeypatch.setenv(f"RNA_V2_HANDOFF_SUMMARY_{suffix}", str(legacy))
    assert getattr(CompactionConfig(_env_file=None), field) == legacy

    monkeypatch.setenv(current_key, str(current))
    assert getattr(CompactionConfig(_env_file=None), field) == current
    assert getattr(CompactionConfig(_env_file=None, **{field: legacy}), field) == legacy


def test_compaction_config_rejects_inverted_thresholds():
    with pytest.raises(ValueError, match="准备比例"):
        CompactionConfig(_env_file=None, prepare_ratio=0.9, hard_ratio=0.8)


def test_cors_origins_parses_comma_separated_values(monkeypatch):
    monkeypatch.delenv("RNA_V2_CORS_ORIGINS", raising=False)
    assert RuntimeSettings(_env_file=None).allowed_cors_origins == [
        "app://rna",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    monkeypatch.setenv("RNA_V2_CORS_ORIGINS", " app://rna , , http://localhost:3000 ")
    assert RuntimeSettings(_env_file=None).allowed_cors_origins == [
        "app://rna",
        "http://localhost:3000",
    ]

    monkeypatch.setenv("RNA_V2_CORS_ORIGINS", "  ")
    assert RuntimeSettings(_env_file=None).allowed_cors_origins == []


def test_api_token_treats_blank_as_missing(monkeypatch):
    monkeypatch.delenv("RNA_V2_API_TOKEN", raising=False)
    assert RuntimeSettings(_env_file=None).api_token is None

    monkeypatch.setenv("RNA_V2_API_TOKEN", "   ")
    assert RuntimeSettings(_env_file=None).api_token is None

    monkeypatch.setenv("RNA_V2_API_TOKEN", "secret-token")
    configured = RuntimeSettings(_env_file=None)
    assert configured.api_token is not None
    assert configured.api_token.get_secret_value() == "secret-token"


def test_api_token_middleware_protects_business_routes():
    secured_app = main.create_app(api_token="secret-token")

    @secured_app.get("/_test/protected")
    async def protected() -> dict[str, bool]:
        return {"ok": True}

    cors_wrapped = CORSMiddleware(
        secured_app,
        allow_origins=["app://rna"],
        allow_credentials=False,
        allow_methods=["GET", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    client = TestClient(cors_wrapped)

    # 缺少令牌或令牌错误时返回 401，并保留 CORS 响应头。
    missing = client.get("/_test/protected", headers={"Origin": "app://rna"})
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert missing.headers["access-control-allow-origin"] == "app://rna"
    assert missing.json()["code"] == "unauthorized"

    wrong = client.get("/_test/protected", headers={"Authorization": "Bearer wrong"})
    assert wrong.status_code == 401

    # 正确令牌可以正常访问。
    allowed = client.get(
        "/_test/protected",
        headers={"Authorization": "Bearer secret-token", "Origin": "app://rna"},
    )
    assert allowed.status_code == 200
    assert allowed.json() == {"ok": True}

    # 浏览器预检不携带 Authorization 头，也应直接放行。
    preflight = client.options(
        "/_test/protected",
        headers={
            "Origin": "app://rna",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "app://rna"
