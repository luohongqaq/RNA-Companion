"""汇总各语音合成引擎专属配置契约。

按引擎拆分专属参数文件，避免单一 `voice.py` 随引擎增多而膨胀。外部调用方仍应
统一从 `contracts.tts` 导入以下类型，而不直接依赖本子包路径。

导出类型：
- `GptSovitsReferenceAudio`、`GptSovitsVoiceConfig`
- `StyleBertVits2VoiceConfig`
- `QwenCloudVoiceConfig`
- `StubVoiceConfig`
"""

from .gptsovits import GptSovitsReferenceAudio, GptSovitsVoiceConfig
from .qwen_cloud import QwenCloudVoiceConfig
from .sbv2 import StyleBertVits2VoiceConfig
from .stub import StubVoiceConfig

__all__ = [
    "GptSovitsReferenceAudio",
    "GptSovitsVoiceConfig",
    "QwenCloudVoiceConfig",
    "StubVoiceConfig",
    "StyleBertVits2VoiceConfig",
]
