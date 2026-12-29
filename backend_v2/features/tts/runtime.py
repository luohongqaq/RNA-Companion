"""装配语音合成（TTS）模块的仓储、本地音频存储、引擎注册表与业务服务。

由 `app/container.py` 在应用启动时构建并交给生命周期退出栈管理。
负责按 `TtsConfig` 注册可用的语音引擎适配器，停机时先终止后台预热任务，再关闭
本地引擎的 HTTP 连接池。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from contracts.tts import TtsProvider
from infrastructure.sqlite import SQLiteDatabase

from .config import TtsConfig
from .input_processor import TtsInputProcessor
from .local_audio_storage import LocalAudioStorage
from .providers import (
    GptSovitsSynthesizer,
    HttpTtsSynthesizer,
    QwenCloudSynthesizer,
    StubTtsSynthesizer,
    StyleBertVits2Synthesizer,
)
from .speech_service import MessageReader, SpeechService
from .synthesizer import TtsSynthesizer
from .tts_store_sqlite import SQLiteTtsStore
from .voice_profile_service import CharacterExistenceChecker, VoiceProfileService


class TtsRuntime:
    """语音合成模块的装配结果与生命周期入口。

    Args:
        database: 应用共享 SQLite 数据库。
        data_dir: 应用数据根目录，音频缓存落在 `data_dir / "tts_cache"`。
        config: 语音合成模块配置。
        read_message: 按 `message_id` 读取单条消息投影的回调（由容器注入）。
        ensure_character_exists: 校验角色存在的回调（由容器注入）。
    """

    def __init__(
        self,
        database: SQLiteDatabase,
        data_dir: Path,
        config: TtsConfig,
        *,
        read_message: MessageReader,
        ensure_character_exists: CharacterExistenceChecker | None = None,
    ) -> None:
        """按配置构建 TTS 仓储、存储、引擎注册表与业务服务。"""
        self.config = config
        self._store = SQLiteTtsStore(database)
        self._audio_storage = LocalAudioStorage(data_dir / "tts_cache")
        self._input_processor = TtsInputProcessor(
            strip_parenthetical=config.strip_parenthetical,
            max_text_length=config.max_text_length,
        )

        # 始终注册占位引擎便于测试与开发联调；非纯 stub 模式时注册本地与云端引擎。
        synthesizers: dict[TtsProvider, TtsSynthesizer] = {
            TtsProvider.STUB: StubTtsSynthesizer(),
        }
        self._http_synthesizers: list[HttpTtsSynthesizer] = []
        if not config.stub:
            http_engines: list[HttpTtsSynthesizer] = [
                GptSovitsSynthesizer(
                    config.gpt_sovits_base_url,
                    timeout_seconds=config.gpt_sovits_timeout_seconds,
                ),
                StyleBertVits2Synthesizer(
                    config.sbv2_base_url,
                    timeout_seconds=config.sbv2_timeout_seconds,
                ),
                QwenCloudSynthesizer(
                    config.qwen_base_url,
                    api_key=config.qwen_api_key_value(),
                    timeout_seconds=config.qwen_timeout_seconds,
                ),
            ]
            self._http_synthesizers.extend(http_engines)
            for engine in http_engines:
                synthesizers[engine.provider] = engine

        self.voice_profile_service = VoiceProfileService(
            self._store,
            self._audio_storage,
            ensure_character_exists=ensure_character_exists,
        )
        self.speech_service = SpeechService(
            config,
            self._store,
            self._audio_storage,
            self._input_processor,
            synthesizers,
            read_message=read_message,
        )

    async def aclose(self) -> None:
        """停止后台语音预热任务并释放引擎 HTTP 连接池。"""
        await self.speech_service.aclose()
        for engine in self._http_synthesizers:
            await engine.aclose()


@asynccontextmanager
async def build_tts_runtime(
    database: SQLiteDatabase,
    data_dir: Path,
    config: TtsConfig,
    *,
    read_message: MessageReader,
    ensure_character_exists: CharacterExistenceChecker | None = None,
) -> AsyncIterator[TtsRuntime]:
    """构建语音合成模块运行时，退出时自动停止后台预热并释放连接。"""
    runtime = TtsRuntime(
        database,
        data_dir,
        config,
        read_message=read_message,
        ensure_character_exists=ensure_character_exists,
    )
    try:
        yield runtime
    finally:
        await runtime.aclose()
