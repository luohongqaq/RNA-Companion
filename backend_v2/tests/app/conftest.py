"""为启动真实应用的测试隔离本机配置和可写资源。"""

import pytest

from app import config, container
from app.config import RuntimeSettings


@pytest.fixture(autouse=True)
def isolate_app_paths(tmp_path, monkeypatch):
    """让自行构建容器的用例也使用临时配置，避免进程环境把读写指回本机目录。"""
    env_file = tmp_path / ".env"
    monkeypatch.setattr(config, "ENV_FILE", env_file)
    monkeypatch.setattr(container, "ENV_FILE", env_file)
    monkeypatch.setenv("RNA_V2_CHARACTERS_DIR", str(tmp_path / "characters"))
    # 这些独立路径优先于 data_root。未显式指定时让它们跟随各用例的数据目录。
    monkeypatch.delenv("RNA_V2_QDRANT_DIR", raising=False)
    monkeypatch.delenv("RNA_V2_LOG_DB_PATH", raising=False)


@pytest.fixture
def settings(tmp_path):
    """为真实启停提供独立的业务库、向量库、日志库和角色目录。"""
    return RuntimeSettings(
        _env_file=None, data_root=tmp_path, db_name="startup.sqlite3",
        qdrant_dir=tmp_path / "vectors", log_db_path=tmp_path / "logs.sqlite3",
        characters_dir=tmp_path / "characters",
    )
