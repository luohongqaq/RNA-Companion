"""阿里云百炼云端 Qwen3-TTS 语音合成引擎适配器子包。

对外导出 `QwenCloudSynthesizer`，供 `features/tts/providers/` 与 `runtime.py` 装配使用。
"""

from .adapter import QwenCloudSynthesizer

__all__ = ["QwenCloudSynthesizer"]
