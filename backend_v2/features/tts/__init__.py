"""语音合成（TTS）功能模块公开入口。

应用容器与路由层通过本包根导入配置、数据库迁移、运行时装配及公开业务服务；
内部领域模型、仓储实现、事务脚本和具体引擎适配器均收敛在模块内部。
"""

from .config import TtsConfig
from .runtime import TtsRuntime, build_tts_runtime
from .script import migrate
from .speech_service import SpeechService
from .voice_profile_service import VoiceProfileService

__all__ = [
    "SpeechService",
    "TtsConfig",
    "TtsRuntime",
    "VoiceProfileService",
    "build_tts_runtime",
    "migrate",
]
