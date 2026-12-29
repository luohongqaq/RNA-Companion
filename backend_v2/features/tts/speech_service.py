"""组织消息语音合成、缓存复用、同键单飞去重、后台预热与设置页试听。

由 HTTP 路由层及回复采用后的后台回调调用。通过容器注入的只读回调读取单条消息，
经 `TtsInputProcessor` 预处理后按角色音色路由到对应 `TtsSynthesizer` 适配器，
并将合成结果原子落盘缓存，确保同一条回复不被重复合成且故障不影响文字回复主链路。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping

from contracts.conversation import MessageRecord
from contracts.tts import (
    CharacterVoiceProfile,
    SpeechAudioResult,
    SpeechSkipReason,
    TtsProvider,
    TtsProviderInfo,
)
from shared.errors import InvalidInputError, NotFoundError, ServiceUnavailable
from shared.time import BackendTime

from .audio_storage import AudioStorage
from .config import TtsConfig
from .domain.audio_cache import AudioCacheRecord
from .domain.synthesis import SynthesisRequest
from .input_processor import TtsInputProcessor
from .synthesizer import PcmListener, TtsSynthesizer
from .tts_store import TtsStore

logger = logging.getLogger("rna_companion.tts")

MessageReader = Callable[[str], Awaitable[MessageRecord | None]]


class _MessageSynthesis:
    """共享同一条消息的合成任务，让晚于预热加入的播放器也能从头播放。"""

    def __init__(self) -> None:
        """片段只保留到本次合成完成，后续重播直接读文件。"""
        self.task: asyncio.Task[SpeechAudioResult]
        self._chunks: list[tuple[int, bytes]] = []
        self._listeners: set[PcmListener] = set()

    def publish(self, rate: int, chunk: bytes) -> None:
        """同步发布片段，监听方只负责入队。"""
        self._chunks.append((rate, chunk))
        for listener in self._listeners:
            listener(rate, chunk)

    async def join(self, listener: PcmListener | None) -> SpeechAudioResult:
        """补发和订阅之间不让出事件循环，单个请求断开也不取消共享任务。"""
        if listener is None:
            return await asyncio.shield(self.task)
        for rate, chunk in self._chunks:
            listener(rate, chunk)
        self._listeners.add(listener)
        try:
            return await asyncio.shield(self.task)
        finally:
            self._listeners.discard(listener)


class SpeechService:
    """消息语音合成与试听业务服务。

    Args:
        config: 语音合成模块运行配置。
        store: 音色档案与音频缓存索引仓储。
        audio_storage: 音频二进制文件存储。
        input_processor: 口语文本预处理器。
        synthesizers: 已注册的语音合成引擎映射。
        read_message: 按 `message_id` 读取单条消息投影的只读回调。
    """

    def __init__(
        self,
        config: TtsConfig,
        store: TtsStore,
        audio_storage: AudioStorage,
        input_processor: TtsInputProcessor,
        synthesizers: Mapping[TtsProvider, TtsSynthesizer],
        *,
        read_message: MessageReader,
    ) -> None:
        """注入语音合成所需配置、仓储、存储、处理器与引擎注册表。"""
        self._config = config
        self._store = store
        self._audio_storage = audio_storage
        self._input_processor = input_processor
        self._synthesizers = dict(synthesizers)
        self._read_message = read_message
        # 同 cache_key 在途任务表：并发到达的后台预热、自动播放与手动点播共享同一次引擎调用。
        self._in_flight: dict[str, _MessageSynthesis] = {}
        # 追踪后台静默预热任务，应用退出时统一取消清理。
        self._background_tasks: set[asyncio.Task[None]] = set()

    async def list_providers(self) -> tuple[TtsProviderInfo, ...]:
        """列出所有已注册语音引擎及其实时可用状态。"""
        synthesizer_list = list(self._synthesizers.values())
        if not synthesizer_list:
            return ()

        health_results = await asyncio.gather(
            *(synthesizer.health_check() for synthesizer in synthesizer_list),
            return_exceptions=True,
        )
        infos: list[TtsProviderInfo] = []
        for synthesizer, health in zip(synthesizer_list, health_results, strict=True):
            available = health is True
            if available:
                detail = ""
            elif synthesizer.is_local:
                detail = "引擎当前不可达或未启动"
            else:
                detail = "未配置云端 API Key"
            infos.append(
                TtsProviderInfo(
                    provider=synthesizer.provider,
                    display_name=synthesizer.display_name,
                    is_local=synthesizer.is_local,
                    available=available,
                    detail=detail,
                )
            )
        return tuple(infos)

    async def synthesize_message(
        self, message_id: str, *, on_pcm: PcmListener | None = None,
    ) -> SpeechAudioResult:
        """获取指定角色回复消息的语音音频（命中缓存直接返回，否则合成并落盘）。

        Args:
            message_id: 对话消息唯一标识。
            on_pcm: 未命中缓存时可接收实时音频片段。

        Returns:
            就绪音频结果，或按业务规则正常跳过的原因。

        Raises:
            NotFoundError: 消息不存在。
            InvalidInputError: 指定消息不是角色回复消息。
            ServiceUnavailable: 角色绑定的语音引擎未在当前运行时注册。
        """
        # 1. 语音总开关关闭时直接正常跳过，不查库也不调引擎。
        if not self._config.enabled:
            return SpeechAudioResult.skipped(SpeechSkipReason.TTS_DISABLED)

        # 2. 通过只读回调读取消息并校验其为角色回复。
        message = await self._read_message(message_id)
        if message is None:
            raise NotFoundError(f"消息不存在：{message_id}")
        if not message.is_character_message:
            raise InvalidInputError("仅支持为角色回复消息合成语音。")

        # 3. 若消息既无日语配音台词、中文正文清洗后又无可朗读内容，直接跳过且无需查音色库。
        prepared_content = self._input_processor.prepare_speech_text(message.content)
        if prepared_content is None and not (message.response_ja and message.response_ja.strip()):
            return SpeechAudioResult.skipped(SpeechSkipReason.EMPTY_SPEECH_TEXT)

        # 4. 读取角色音色档案并检查启用状态。
        profile = await self._store.get_voice_profile(message.character_id)
        if profile is None:
            return SpeechAudioResult.skipped(SpeechSkipReason.VOICE_NOT_CONFIGURED)
        if not profile.enabled:
            return SpeechAudioResult.skipped(SpeechSkipReason.VOICE_DISABLED)

        # 5. 按角色语音目标语种选择待朗读文本：日语配音优先念 response_ja，缺失时回退中文。
        if profile.requires_japanese_speech and message.response_ja:
            speech_text = self._input_processor.prepare_speech_text(message.response_ja)
        else:
            speech_text = prepared_content
        if speech_text is None:
            return SpeechAudioResult.skipped(SpeechSkipReason.EMPTY_SPEECH_TEXT)

        # 5. 计算确定性缓存键，优先尝试命中本地音频缓存。
        cache_key = AudioCacheRecord.build_cache_key(
            message_id=message.message_id,
            speech_text=speech_text,
            emotion=message.expression_name,
            config_fingerprint=profile.config_fingerprint,
        )
        cached = await self._try_read_cached_audio(cache_key)
        if cached is not None:
            return cached

        # 6. 未命中本地音频：执行语音合成并落盘（同键并发请求共享同一次合成任务）。
        return await self._synthesize_message_audio(
            cache_key=cache_key,
            message=message,
            speech_text=speech_text,
            profile=profile,
            on_pcm=on_pcm,
        )

    def schedule_message_synthesis(self, message_id: str) -> None:
        """在回复采用后静默触发后台语音合成与缓存，异常完全隔离。

        只要开启了语音功能，新回复都会后台预合成并落盘；前端自动播放开关只决定
        拿到音频后是否立即播放。与前端并发到达的请求通过 `_in_flight` 共享同一次合成。

        Args:
            message_id: 刚被采用的角色回复消息标识。
        """
        if not self._config.enabled:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        task = loop.create_task(
            self._run_background_synthesis(message_id),
            name=f"tts.prewarm.{message_id}",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def preview(
        self,
        character_id: str,
        text: str,
        *,
        emotion: str | None = None,
        speed: float | None = None,
        on_pcm: PcmListener | None = None,
    ) -> SpeechAudioResult:
        """使用角色当前音色配置即时试听一段文本，不写入音频缓存。

        Args:
            character_id: 角色标识。
            text: 试听文本。
            emotion: 可选情绪表情名称。
            speed: 可选临时覆盖语速；缺省沿用音色档案默认语速。
            on_pcm: 可选的实时试听回调。

        Returns:
            合成得到的音频结果，或正常跳过原因。
        """
        if not self._config.enabled:
            return SpeechAudioResult.skipped(SpeechSkipReason.TTS_DISABLED)

        speech_text = self._input_processor.prepare_speech_text(text)
        if speech_text is None:
            return SpeechAudioResult.skipped(SpeechSkipReason.EMPTY_SPEECH_TEXT)

        profile = await self._store.get_voice_profile(character_id)
        if profile is None:
            return SpeechAudioResult.skipped(SpeechSkipReason.VOICE_NOT_CONFIGURED)

        effective_speed = profile.speed if speed is None else speed
        synthesizer = self._resolve_synthesizer(profile.provider)
        audio = await synthesizer.synthesize_stream(
            SynthesisRequest(
                speech_text=speech_text,
                provider=profile.provider,
                provider_config=profile.provider_config,
                speed=effective_speed,
                emotion=emotion,
            ),
            on_pcm,
        )
        return SpeechAudioResult.ready(
            audio_bytes=audio.audio_bytes,
            media_type=audio.media_type,
            provider=profile.provider,
            speech_text=speech_text,
            cache_hit=False,
        )

    async def aclose(self) -> None:
        """取消所有后台预热与在途合成任务并等待收尾。"""
        pending = [*self._background_tasks, *(job.task for job in self._in_flight.values())]
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._background_tasks.clear()
        self._in_flight.clear()

    async def _try_read_cached_audio(self, cache_key: str) -> SpeechAudioResult | None:
        """检查索引与本地文件是否双双有效；若文件缺失或损坏则清理悬空索引。"""
        record = await self._store.get_audio_cache(cache_key)
        if record is None:
            return None

        audio_bytes = await self._audio_storage.read_audio(record.relative_path)
        if audio_bytes is None:
            # 磁盘文件被外部删除或损坏为空文件：清掉悬空索引，交由后续流程重新合成。
            await self._store.delete_audio_cache(cache_key)
            return None

        await self._store.touch_audio_cache(cache_key)
        return record.to_audio_result(audio_bytes, cache_hit=True)

    async def _synthesize_message_audio(
        self,
        *,
        cache_key: str,
        message: MessageRecord,
        speech_text: str,
        profile: CharacterVoiceProfile,
        on_pcm: PcmListener | None,
    ) -> SpeechAudioResult:
        """合成单条消息语音并落盘；同一 `cache_key` 的并发请求共享在途任务。"""
        job = self._in_flight.get(cache_key)
        if job is None:
            job = _MessageSynthesis()
            job.task = asyncio.create_task(
                self._generate_and_save_audio(
                    on_pcm=job.publish,
                    cache_key=cache_key,
                    message=message,
                    speech_text=speech_text,
                    profile=profile,
                ),
                name=f"tts.synth.{cache_key[:12]}",
            )
            self._in_flight[cache_key] = job

            def _cleanup(finished: asyncio.Task[SpeechAudioResult]) -> None:
                """最后一个播放器断开后也要回收任务及异常。"""
                if not finished.cancelled():
                    finished.exception()
                if self._in_flight.get(cache_key) is job:
                    self._in_flight.pop(cache_key, None)

            job.task.add_done_callback(_cleanup)

        return await job.join(on_pcm)

    async def _generate_and_save_audio(
        self,
        *,
        on_pcm: PcmListener,
        cache_key: str,
        message: MessageRecord,
        speech_text: str,
        profile: CharacterVoiceProfile,
    ) -> SpeechAudioResult:
        """执行真实语音合成、原子落盘与写入数据库缓存索引。"""
        synthesizer = self._resolve_synthesizer(profile.provider)
        audio = await synthesizer.synthesize_stream(
            SynthesisRequest(
                speech_text=speech_text,
                provider=profile.provider,
                provider_config=profile.provider_config,
                speed=profile.speed,
                emotion=message.expression_name,
            ),
            on_pcm,
        )

        # 先把音频文件原子写盘，再写数据库索引，避免出现“索引存在但文件未写完”的窗口。
        relative_path = await self._audio_storage.save_audio(
            character_id=message.character_id,
            cache_key=cache_key,
            file_extension=audio.file_extension,
            audio_bytes=audio.audio_bytes,
        )
        now = BackendTime.now()
        record = AudioCacheRecord(
            cache_key=cache_key,
            message_id=message.message_id,
            character_id=message.character_id,
            provider=profile.provider,
            speech_text=speech_text,
            emotion=message.expression_name,
            media_type=audio.media_type,
            relative_path=relative_path,
            byte_size=audio.byte_size,
            created_at=now,
            last_accessed_at=now,
        )
        await self._store.save_audio_cache(record)
        return record.to_audio_result(audio.audio_bytes, cache_hit=False)

    async def _run_background_synthesis(self, message_id: str) -> None:
        """执行单次静默后台预合成，捕获并记录所有故障以免影响主流程。"""
        try:
            await self.synthesize_message(message_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "tts.background_synthesis_failed message_id=%s",
                message_id,
                exc_info=True,
            )

    def _resolve_synthesizer(self, provider: TtsProvider) -> TtsSynthesizer:
        """按引擎标识查找已注册的合成器适配器。"""
        synthesizer = self._synthesizers.get(provider)
        if synthesizer is None:
            raise ServiceUnavailable(f"语音引擎 {provider.value} 当前未在服务端启用或注册。")
        return synthesizer
