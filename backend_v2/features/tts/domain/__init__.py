"""导出语音合成（TTS）模块的内部领域模型。

仅供 `features/tts/` 内部服务、仓储与适配器使用，跨模块调用方请从 `contracts.tts` 导入。
"""

from .audio_cache import AudioCacheRecord
from .synthesis import SynthesisRequest, SynthesizedAudio

__all__ = [
    "AudioCacheRecord",
    "SynthesisRequest",
    "SynthesizedAudio",
]
