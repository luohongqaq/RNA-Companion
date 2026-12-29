"""把本机的模型环境变量挡在测试之外。

`RNA_REPLY_*` / `DEFAULT_*` 这几项是开发者在真机上配的；测试要看到的是自己造的环境，
不能因为机器上配了密钥就换个分支。
"""

from os import environ

import pytest

MODEL_ENV_SUFFIXES = ("BASE_URL", "MODEL", "API_KEY")
MODEL_ENV_PREFIXES = ("RNA_REPLY_", "DEFAULT_")
MODEL_ENV_KEYS = {prefix + suffix for prefix in MODEL_ENV_PREFIXES for suffix in MODEL_ENV_SUFFIXES}


@pytest.fixture(autouse=True)
def isolate_model_environment(monkeypatch):
    """清掉进程里已有的模型连接环境变量。

    Args:
        monkeypatch: pytest 的改写工具，用例结束后自动恢复。
    """

    for key in environ.copy():
        if key.upper() in MODEL_ENV_KEYS:
            monkeypatch.delenv(key)
