"""定义静音占位语音合成引擎的最小配置契约。

供自动化测试及无 GPU 环境下的开发联调使用，仅保留用于区分不同角色的标签字段。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True, slots=True)
class StubVoiceConfig:
    """占位测试引擎的最小配置。

    Attributes:
        voice_label: 仅用于区分不同角色的测试音色标签。
    """

    voice_label: str = "default"

    def __post_init__(self) -> None:
        """校验测试标签非空。"""
        cleaned = self.voice_label.strip()
        if not cleaned:
            raise ValueError("测试音色标签不能为空。")
        object.__setattr__(self, "voice_label", cleaned)

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的字典。"""
        return {"voice_label": self.voice_label}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> StubVoiceConfig:
        """从字典还原测试引擎配置。"""
        return cls(voice_label=str(payload.get("voice_label", "default")))
