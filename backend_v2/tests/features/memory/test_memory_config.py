"""验证记忆开关与登记节奏的取值和校验。"""

import pytest
from pydantic import ValidationError

from features.memory import MemoryConfig


def test_memory_is_on_by_default(monkeypatch):
    monkeypatch.delenv("RNA_V2_MEMORY_ENABLED", raising=False)
    config = MemoryConfig(_env_file=None)

    assert config.enabled is True
    assert config.pool_size == 2
    assert config.registration_batch_size == 32
    assert config.registration_polling_interval == 60.0


def test_memory_reads_the_environment(monkeypatch):
    monkeypatch.setenv("RNA_V2_MEMORY_ENABLED", "1")
    monkeypatch.setenv("RNA_V2_MEMORY_POOL_SIZE", "3")
    monkeypatch.setenv("RNA_V2_MEMORY_PAGE_SIZE", "8")
    monkeypatch.setenv("RNA_V2_MEMORY_POLL_SECONDS", "2.5")

    config = MemoryConfig(_env_file=None)

    assert config.enabled is True
    assert (config.pool_size, config.registration_batch_size) == (3, 8)
    assert config.registration_polling_interval == 2.5


@pytest.mark.parametrize(("key", "value"), [
    ("RNA_V2_MEMORY_POOL_SIZE", "0"),
    ("RNA_V2_MEMORY_PAGE_SIZE", "0"),
    ("RNA_V2_MEMORY_POLL_SECONDS", "0"),
])
def test_memory_rejects_out_of_range_values(monkeypatch, key, value):
    monkeypatch.setenv(key, value)

    with pytest.raises(ValidationError):
        MemoryConfig(_env_file=None)
