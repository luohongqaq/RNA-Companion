"""通过 HTTP 验证语音合成（TTS）与角色音色档案接口契约。"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from contracts.conversation import MessageRecord
from contracts.tts import TtsProvider
from features.tts import SpeechService, TtsConfig, TtsRuntime, VoiceProfileService, migrate as migrate_tts
from features.tts.domain import SynthesisRequest, SynthesizedAudio
from features.tts.input_processor import TtsInputProcessor
from features.tts.local_audio_storage import LocalAudioStorage
from features.tts.synthesizer import TtsSynthesizer
from features.tts.tts_store_sqlite import SQLiteTtsStore
from infrastructure.sqlite import SQLiteDatabase
from shared.errors import NotFoundError, TemporaryFailure
from tests.support.app_container import stub_container


class FailingSynthesizer(TtsSynthesizer):
    """始终抛出暂时性故障的合成器替身，用于验证 HTTP 503 降级。"""

    @property
    def provider(self) -> TtsProvider:
        return TtsProvider.STUB

    @property
    def display_name(self) -> str:
        return "Failing Stub"

    @property
    def is_local(self) -> bool:
        return True

    async def synthesize(self, request: SynthesisRequest) -> SynthesizedAudio:
        raise TemporaryFailure("本地 GPT-SoVITS 未启动")

    async def health_check(self) -> bool:
        return False


def _sample_messages() -> dict[str, MessageRecord]:
    return {
        "msg-1": MessageRecord(
            message_id="msg-1",
            conversation_id="conv-1",
            character_id="kizuna",
            role="character",
            content="早安呀！✨",
            expression_name="happy",
        ),
        "msg-empty": MessageRecord(
            message_id="msg-empty",
            conversation_id="conv-1",
            character_id="kizuna",
            role="character",
            content="😊✨",
            expression_name=None,
        ),
    }


@pytest.mark.asyncio
async def test_voice_profile_crud_and_audio_stream_flow(tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "app.db")
    await db.open()
    await migrate_tts(db)
    messages = _sample_messages()

    async def read_message(message_id: str) -> MessageRecord | None:
        return messages.get(message_id)

    async def ensure_character_exists(character_id: str) -> None:
        if character_id != "kizuna":
            raise NotFoundError(f"角色不存在：{character_id}")

    runtime = TtsRuntime(
        db,
        tmp_path,
        TtsConfig(enabled=True, stub=True),
        read_message=read_message,
        ensure_character_exists=ensure_character_exists,
    )
    app = create_app()
    app.state.container = stub_container(
        tts_voice_profile_service=runtime.voice_profile_service,
        tts_speech_service=runtime.speech_service,
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. 引擎列表
            providers_resp = await client.get("/api/v1/tts/providers")
            assert providers_resp.status_code == 200
            assert providers_resp.json()["items"][0]["provider"] == "stub"
            assert providers_resp.json()["items"][0]["available"] is True

            # 2. 未配置音色时查档案返回 404，拉音频返回 204 正常跳过
            assert (await client.get("/api/v1/characters/kizuna/voice")).status_code == 404
            skip_resp = await client.get("/api/v1/tts/messages/msg-1/audio")
            assert skip_resp.status_code == 204
            assert skip_resp.headers["x-tts-skip-reason"] == "voice_not_configured"

            # 3. 保存非法 GPT-SoVITS 参数返回 422
            bad_resp = await client.put(
                "/api/v1/characters/kizuna/voice",
                json={"provider": "gpt_sovits", "provider_config": {}},
            )
            assert bad_resp.status_code == 422

            # 4. 正常保存角色音色档案
            put_resp = await client.put(
                "/api/v1/characters/kizuna/voice",
                json={
                    "provider": "stub",
                    "enabled": True,
                    "speed": 1.1,
                    "provider_config": {"voice_label": "kizuna"},
                },
            )
            assert put_resp.status_code == 200
            assert put_resp.json()["character_id"] == "kizuna"
            assert put_resp.json()["speed"] == 1.1

            get_resp = await client.get("/api/v1/characters/kizuna/voice")
            assert get_resp.status_code == 200
            assert get_resp.json()["config_fingerprint"] == put_resp.json()["config_fingerprint"]

            # 5. 首次拉取消息语音返回 200 WAV，二次拉取命中缓存
            first_audio = await client.get("/api/v1/tts/messages/msg-1/audio")
            assert first_audio.status_code == 200
            assert first_audio.headers["content-type"].startswith("audio/wav")
            assert first_audio.headers["x-tts-cache-hit"] == "false"
            assert first_audio.headers["x-tts-provider"] == "stub"
            assert first_audio.content.startswith(b"RIFF")

            second_audio = await client.get("/api/v1/tts/messages/msg-1/audio?stream=true")
            assert second_audio.status_code == 200
            assert second_audio.headers["x-tts-cache-hit"] == "true"
            assert second_audio.content == first_audio.content

            # 6. 纯 Emoji 消息返回 204 + empty_speech_text
            empty_audio = await client.get("/api/v1/tts/messages/msg-empty/audio?stream=true")
            assert empty_audio.status_code == 204
            assert empty_audio.headers["x-tts-skip-reason"] == "empty_speech_text"

            # 7. 试听接口返回音频且不缓存
            preview_resp = await client.post(
                "/api/v1/tts/preview",
                json={"character_id": "kizuna", "text": "试听一句", "emotion": "happy"},
            )
            assert preview_resp.status_code == 200
            assert preview_resp.headers["cache-control"] == "no-store"
            assert preview_resp.content.startswith(b"RIFF")

            # 8. 删除音色返回 204，再次查询返回 404
            del_resp = await client.delete("/api/v1/characters/kizuna/voice")
            assert del_resp.status_code == 204
            assert (await client.get("/api/v1/characters/kizuna/voice")).status_code == 404
    finally:
        await runtime.aclose()
        await db.close()


@pytest.mark.asyncio
async def test_temporary_failure_maps_to_http_503(tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "app_503.db")
    await db.open()
    await migrate_tts(db)
    messages = _sample_messages()

    store = SQLiteTtsStore(db)
    storage = LocalAudioStorage(tmp_path / "tts_cache")
    voice_service = VoiceProfileService(store, storage)
    speech_service = SpeechService(
        TtsConfig(enabled=True, stub=True),
        store,
        storage,
        TtsInputProcessor(),
        {TtsProvider.STUB: FailingSynthesizer()},
        read_message=lambda mid: _async_get(messages, mid),
    )

    app = create_app()
    app.state.container = stub_container(
        tts_voice_profile_service=voice_service,
        tts_speech_service=speech_service,
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.put(
                "/api/v1/characters/kizuna/voice",
                json={"provider": "stub", "provider_config": {"voice_label": "kizuna"}},
            )
            resp = await client.get("/api/v1/tts/messages/msg-1/audio")
            assert resp.status_code == 503
            assert resp.json()["code"] == "temporary_failure"
            failed_stream = await client.get("/api/v1/tts/messages/msg-1/audio?stream=true")
            assert failed_stream.status_code == 503
    finally:
        await speech_service.aclose()
        await db.close()


@pytest.mark.asyncio
async def test_stream_preview_returns_pcm_with_sample_rate() -> None:
    class PreviewService:
        async def preview(self, character_id, text, *, emotion, speed, on_pcm):
            on_pcm(24000, b"ab")
            on_pcm(24000, b"cd")

    app = create_app()
    app.state.container = stub_container(tts_speech_service=PreviewService())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post(
            "/api/v1/tts/preview?stream=true",
            json={"character_id": "kizuna", "text": "试听一句"},
        )
        assert result.headers["content-type"] == "audio/x-pcm;rate=24000"
        assert result.content == b"abcd"


async def _async_get(messages: dict[str, MessageRecord], message_id: str) -> MessageRecord | None:
    return messages.get(message_id)
