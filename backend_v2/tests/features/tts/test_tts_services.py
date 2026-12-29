from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from contracts.conversation import MessageCommand, MessageRecord
from contracts.tts import (
    SaveVoiceProfileCommand,
    SpeechSkipReason,
    StubVoiceConfig,
    TtsProvider,
)
from features.conversation import ContextService, ConversationService, MessageService, migrate as migrate_conversation
from features.conversation.conversation_store_sqlite import SQLiteConversationStore
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from features.conversation.store.orm_models import MessageRow
from features.tts import SpeechService, TtsConfig, TtsRuntime, VoiceProfileService, migrate as migrate_tts
from features.tts.domain import SynthesisRequest, SynthesizedAudio
from features.tts.input_processor import TtsInputProcessor
from features.tts.local_audio_storage import LocalAudioStorage
from features.tts.synthesizer import TtsSynthesizer
from features.tts.tts_store_sqlite import SQLiteTtsStore
from infrastructure.sqlite import SQLiteDatabase
from shared.errors import InvalidInputError, NotFoundError, TemporaryFailure
from shared.time import BackendTime


class CountingStubSynthesizer(TtsSynthesizer):
    """记录调用次数并支持模拟延迟与故障的测试合成器。"""

    def __init__(self, *, delay_seconds: float = 0.0, fail: bool = False) -> None:
        self.delay_seconds = delay_seconds
        self.fail = fail
        self.calls: list[SynthesisRequest] = []

    @property
    def provider(self) -> TtsProvider:
        return TtsProvider.STUB

    @property
    def display_name(self) -> str:
        return "Counting Stub"

    @property
    def is_local(self) -> bool:
        return True

    async def synthesize(self, request: SynthesisRequest) -> SynthesizedAudio:
        self.calls.append(request)
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        if self.fail:
            raise TemporaryFailure("模拟引擎故障")
        payload = f"WAV:{request.speech_text}:{request.speed}:{request.emotion}".encode("utf-8")
        return SynthesizedAudio(
            audio_bytes=payload,
            media_type="audio/wav",
            file_extension="wav",
        )

    async def health_check(self) -> bool:
        return not self.fail


def _make_message(
    message_id: str = "msg-1",
    *,
    character_id: str = "kizuna",
    role: str = "character",
    content: str = "早安呀！✨",
    expression_name: str | None = "happy",
) -> MessageRecord:
    return MessageRecord(
        message_id=message_id,
        conversation_id="conv-1",
        character_id=character_id,
        role=role,
        content=content,
        expression_name=expression_name,
    )


async def _build_services(
    tmp_path: Path,
    messages: dict[str, MessageRecord],
    *,
    enabled: bool = True,
    synthesizer: CountingStubSynthesizer | None = None,
    existing_characters: set[str] | None = None,
):
    db = SQLiteDatabase(tmp_path / "tts_service.db")
    await db.open()
    await migrate_tts(db)

    store = SQLiteTtsStore(db)
    storage = LocalAudioStorage(tmp_path / "tts_cache")
    synth = synthesizer or CountingStubSynthesizer()
    config = TtsConfig(enabled=enabled, stub=True)

    async def ensure_exists(character_id: str) -> None:
        if existing_characters is not None and character_id not in existing_characters:
            raise NotFoundError(f"角色不存在：{character_id}")

    async def read_message(message_id: str) -> MessageRecord | None:
        return messages.get(message_id)

    voice_service = VoiceProfileService(
        store,
        storage,
        ensure_character_exists=ensure_exists,
    )
    speech_service = SpeechService(
        config,
        store,
        storage,
        TtsInputProcessor(),
        {TtsProvider.STUB: synth},
        read_message=read_message,
    )
    return db, store, storage, synth, voice_service, speech_service


class TestSpeechAndVoiceServices:
    @pytest.mark.asyncio
    async def test_synthesize_cache_hit_and_invalidation_on_profile_change(self, tmp_path: Path) -> None:
        messages = {"msg-1": _make_message()}
        db, _, _, synth, voice_service, speech_service = await _build_services(
            tmp_path, messages, existing_characters={"kizuna"},
        )
        try:
            await voice_service.save_voice_profile(
                "kizuna",
                SaveVoiceProfileCommand(
                    provider=TtsProvider.STUB,
                    provider_config=StubVoiceConfig(voice_label="v1"),
                    speed=1.0,
                ),
            )

            # 首次合成：调用引擎并落盘
            first = await speech_service.synthesize_message("msg-1")
            assert first.has_audio is True
            assert first.cache_hit is False
            assert first.speech_text == "早安呀！"
            assert len(synth.calls) == 1

            # 第二次请求：直接命中缓存，不再调用引擎
            second = await speech_service.synthesize_message("msg-1")
            assert second.has_audio is True
            assert second.cache_hit is True
            assert second.audio_bytes == first.audio_bytes
            assert len(synth.calls) == 1

            # 修改角色语速：指纹变化，自动触发重新合成
            await voice_service.save_voice_profile(
                "kizuna",
                SaveVoiceProfileCommand(
                    provider=TtsProvider.STUB,
                    provider_config=StubVoiceConfig(voice_label="v1"),
                    speed=1.25,
                ),
            )
            third = await speech_service.synthesize_message("msg-1")
            assert third.cache_hit is False
            assert third.audio_bytes != first.audio_bytes
            assert len(synth.calls) == 2
        finally:
            await speech_service.aclose()
            await db.close()

    @pytest.mark.asyncio
    async def test_single_flight_deduplicates_concurrent_requests(self, tmp_path: Path) -> None:
        messages = {"msg-1": _make_message()}
        synth = CountingStubSynthesizer(delay_seconds=0.05)
        db, _, _, synth, voice_service, speech_service = await _build_services(
            tmp_path, messages, synthesizer=synth,
        )
        try:
            await voice_service.save_voice_profile(
                "kizuna",
                SaveVoiceProfileCommand(provider=TtsProvider.STUB, provider_config=StubVoiceConfig()),
            )

            results = await asyncio.gather(
                speech_service.synthesize_message("msg-1"),
                speech_service.synthesize_message("msg-1"),
                speech_service.synthesize_message("msg-1"),
            )
            assert len(synth.calls) == 1
            assert results[0].audio_bytes == results[1].audio_bytes == results[2].audio_bytes
        finally:
            await speech_service.aclose()
            await db.close()

    @pytest.mark.asyncio
    async def test_rebuilds_audio_when_disk_cache_file_missing(self, tmp_path: Path) -> None:
        messages = {"msg-1": _make_message()}
        db, _, storage, synth, voice_service, speech_service = await _build_services(tmp_path, messages)
        try:
            await voice_service.save_voice_profile(
                "kizuna",
                SaveVoiceProfileCommand(provider=TtsProvider.STUB, provider_config=StubVoiceConfig()),
            )
            first = await speech_service.synthesize_message("msg-1")
            assert len(synth.calls) == 1

            # 手动删掉硬盘缓存文件，模拟外部清理或文件丢失
            for file in (storage.root_dir / "kizuna").iterdir():
                file.unlink()

            rebuilt = await speech_service.synthesize_message("msg-1")
            assert rebuilt.cache_hit is False
            assert rebuilt.audio_bytes == first.audio_bytes
            assert len(synth.calls) == 2
        finally:
            await speech_service.aclose()
            await db.close()

    @pytest.mark.asyncio
    async def test_skip_reasons_and_error_validation(self, tmp_path: Path) -> None:
        messages = {
            "msg-user": _make_message("msg-user", role="user", content="你好"),
            "msg-emoji": _make_message("msg-emoji", content="😊✨……"),
            "msg-ok": _make_message("msg-ok", content="你好呀"),
        }

        # 1. 总开关关闭
        db_off, _, _, _, _, speech_off = await _build_services(tmp_path / "off", messages, enabled=False)
        try:
            res = await speech_off.synthesize_message("msg-ok")
            assert res.skip_reason is SpeechSkipReason.TTS_DISABLED
        finally:
            await speech_off.aclose()
            await db_off.close()

        # 2. 开启后的各类跳过与校验
        db, _, _, _, voice_service, speech_service = await _build_services(
            tmp_path / "on", messages, existing_characters={"kizuna"},
        )
        try:
            with pytest.raises(NotFoundError):
                await speech_service.synthesize_message("missing")

            with pytest.raises(InvalidInputError):
                await speech_service.synthesize_message("msg-user")

            with pytest.raises(NotFoundError):
                await voice_service.save_voice_profile(
                    "unknown-char",
                    SaveVoiceProfileCommand(provider=TtsProvider.STUB, provider_config=StubVoiceConfig()),
                )

            # 口语清洗为空
            empty_res = await speech_service.synthesize_message("msg-emoji")
            assert empty_res.skip_reason is SpeechSkipReason.EMPTY_SPEECH_TEXT

            # 未配置音色
            unconfigured = await speech_service.synthesize_message("msg-ok")
            assert unconfigured.skip_reason is SpeechSkipReason.VOICE_NOT_CONFIGURED

            # 音色已禁用
            await voice_service.save_voice_profile(
                "kizuna",
                SaveVoiceProfileCommand(
                    provider=TtsProvider.STUB,
                    provider_config=StubVoiceConfig(),
                    enabled=False,
                ),
            )
            disabled = await speech_service.synthesize_message("msg-ok")
            assert disabled.skip_reason is SpeechSkipReason.VOICE_DISABLED
        finally:
            await speech_service.aclose()
            await db.close()

    @pytest.mark.asyncio
    async def test_preview_does_not_cache_and_delete_cleans_cache_files(self, tmp_path: Path) -> None:
        messages = {"msg-1": _make_message()}
        db, _, storage, synth, voice_service, speech_service = await _build_services(tmp_path, messages)
        try:
            await voice_service.save_voice_profile(
                "kizuna",
                SaveVoiceProfileCommand(provider=TtsProvider.STUB, provider_config=StubVoiceConfig()),
            )

            preview_result = await speech_service.preview("kizuna", "试听一下", emotion="happy", speed=1.2)
            assert preview_result.has_audio is True
            assert preview_result.cache_hit is False
            # 试听不落盘缓存
            assert not (storage.root_dir / "kizuna").exists()

            # 正式合成后落盘，再删音色档案应同步清理磁盘缓存
            await speech_service.synthesize_message("msg-1")
            assert list((storage.root_dir / "kizuna").iterdir())

            assert await voice_service.delete_voice_profile("kizuna") is True
            assert list((storage.root_dir / "kizuna").iterdir()) == []
            assert len(synth.calls) == 2
        finally:
            await speech_service.aclose()
            await db.close()

    @pytest.mark.asyncio
    async def test_background_prewarm_isolates_failure_and_caches_on_success(self, tmp_path: Path) -> None:
        messages = {"msg-1": _make_message()}
        synth = CountingStubSynthesizer(fail=True)
        db, _, _, synth, voice_service, speech_service = await _build_services(
            tmp_path, messages, synthesizer=synth,
        )
        try:
            await voice_service.save_voice_profile(
                "kizuna",
                SaveVoiceProfileCommand(provider=TtsProvider.STUB, provider_config=StubVoiceConfig()),
            )
            # 故障时后台预热不向外抛异常
            speech_service.schedule_message_synthesis("msg-1")
            await asyncio.sleep(0.05)
            assert len(synth.calls) == 1

            # 恢复后后台预热落盘，随后前端点播直接命中缓存
            synth.fail = False
            speech_service.schedule_message_synthesis("msg-1")
            await asyncio.sleep(0.05)

            result = await speech_service.synthesize_message("msg-1")
            assert result.cache_hit is True
            assert len(synth.calls) == 2
        finally:
            await speech_service.aclose()
            await db.close()

    @pytest.mark.asyncio
    async def test_runtime_wiring_with_real_conversation_read_message(self, tmp_path: Path) -> None:
        db = SQLiteDatabase(tmp_path / "app.db")
        await db.open()
        try:
            await migrate_conversation(db)
            await migrate_tts(db)

            conv_store = SQLiteConversationStore(db)
            msg_service = MessageService(conv_store, reply_job_store=SQLiteReplyJobStore(db))
            ctx_service = ContextService(conv_store)

            opened = await conv_store.get_or_create_conversation("kizuna")
            accepted = await msg_service.accept_message(
                opened.conversation.conversation_id,
                MessageCommand(request_id="req-1", content="你好"),
            )

            # 模拟一条已采用的角色回复消息落库
            async with db.transaction() as session:
                reply_row = MessageRow.record_character_reply(
                    turn_id=accepted.turn_id,
                    message_seq=2,
                    content="早安，见到你真开心！✨",
                    now=BackendTime.now(),
                    pose_name="wave",
                    expression_name="happy",
                )
                session.add(reply_row)
                reply_message_id = reply_row.message_id

            runtime = TtsRuntime(
                db,
                tmp_path,
                TtsConfig(enabled=True, stub=True),
                read_message=ctx_service.read_message,
            )
            try:
                providers = await runtime.speech_service.list_providers()
                assert [p.provider for p in providers] == [TtsProvider.STUB]
                assert providers[0].available is True

                await runtime.voice_profile_service.save_voice_profile(
                    "kizuna",
                    SaveVoiceProfileCommand(provider=TtsProvider.STUB, provider_config=StubVoiceConfig()),
                )
                audio = await runtime.speech_service.synthesize_message(reply_message_id)
                assert audio.has_audio is True
                assert audio.speech_text == "早安，见到你真开心！"
                assert audio.media_type == "audio/wav"
            finally:
                await runtime.aclose()
        finally:
            await db.close()
