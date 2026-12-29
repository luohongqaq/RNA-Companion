"""本地 GPT-SoVITS 语音合成引擎适配器子包。

对外导出 `GptSovitsSynthesizer`，供 `features/tts/providers/` 与 `runtime.py` 装配使用。
"""

from .adapter import GptSovitsSynthesizer

__all__ = ["GptSovitsSynthesizer"]
