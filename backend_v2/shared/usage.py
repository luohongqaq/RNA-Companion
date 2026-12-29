"""在异步调用链中传递当前模型调用归属的角色标识。

业务入口在开始处理某个角色的回复、召回、记忆或压缩时绑定角色标识，
基础设施层的模型客户端在记账时读取它，避免在多层中间签名中重复传参。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_current_character_id: ContextVar[str] = ContextVar("usage_character_id", default="")


def current_usage_character() -> str:
    """返回当前上下文绑定的角色标识，未绑定时返回空串。"""
    return _current_character_id.get()


@contextmanager
def bind_usage_character(character_id: str | None) -> Iterator[None]:
    """在当前异步上下文内临时绑定用量统计归属的角色标识。

    Args:
        character_id: 角色标识；为空时保留空串（表示全局/测试调用）。
    """
    previous_binding = _current_character_id.set((character_id or "").strip())
    try:
        yield
    finally:
        _current_character_id.reset(previous_binding)
