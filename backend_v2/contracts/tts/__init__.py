"""对外公开语音合成（TTS）模块的业务契约。

路由层与外部调用方统一从 `contracts.tts` 导入引擎标识、角色音色档案及音频结果类型，
不依赖具体内部文件名，也不触碰底层引擎协议与存储细节。

各文件职责：
- `provider.py`：语音引擎枚举 `TtsProvider` 与运行状态视图 `TtsProviderInfo`。
- `voice.py`：角色音色档案 `CharacterVoiceProfile`、保存命令 `SaveVoiceProfileCommand`、
  引擎专属参数联合类型 `VoiceProviderConfig`（含 `GptSovitsReferenceAudio`、
  `GptSovitsVoiceConfig`、`StyleBertVits2VoiceConfig`、`QwenCloudVoiceConfig`、`StubVoiceConfig`），以及配置解析与校验工具
  `parse_provider_config`、`validate_provider_config_match`、`compute_voice_config_fingerprint`。
- `speech.py`：语音合成结果 `SpeechAudioResult` 与正常跳过原因 `SpeechSkipReason`。
"""

from .provider import TtsProvider, TtsProviderInfo
from .speech import SpeechAudioResult, SpeechSkipReason
from .voice import (
    CharacterVoiceProfile,
    GptSovitsReferenceAudio,
    GptSovitsVoiceConfig,
    QwenCloudVoiceConfig,
    SaveVoiceProfileCommand,
    StubVoiceConfig,
    StyleBertVits2VoiceConfig,
    VoiceProviderConfig,
    compute_voice_config_fingerprint,
    parse_provider_config,
    validate_provider_config_match,
)

__all__ = [
    "CharacterVoiceProfile",
    "GptSovitsReferenceAudio",
    "GptSovitsVoiceConfig",
    "QwenCloudVoiceConfig",
    "SaveVoiceProfileCommand",
    "SpeechAudioResult",
    "SpeechSkipReason",
    "StubVoiceConfig",
    "StyleBertVits2VoiceConfig",
    "TtsProvider",
    "TtsProviderInfo",
    "VoiceProviderConfig",
    "compute_voice_config_fingerprint",
    "parse_provider_config",
    "validate_provider_config_match",
]
