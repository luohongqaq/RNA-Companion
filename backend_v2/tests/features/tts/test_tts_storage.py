from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from contracts.tts import (
    GptSovitsReferenceAudio,
    GptSovitsVoiceConfig,
    SaveVoiceProfileCommand,
    StubVoiceConfig,
    TtsProvider,
)
from features.tts.domain import AudioCacheRecord
from features.tts.local_audio_storage import LocalAudioStorage
from features.tts.script import migrate as migrate_tts
from features.tts.tts_store_sqlite import SQLiteTtsStore
from infrastructure.sqlite import SQLiteDatabase


def _sample_gptsovits_command(*, speed: float = 1.0, enabled: bool = True) -> SaveVoiceProfileCommand:
    return SaveVoiceProfileCommand(
        provider=TtsProvider.GPT_SOVITS,
        provider_config=GptSovitsVoiceConfig(
            default_reference=GptSovitsReferenceAudio(
                ref_audio_path=r"D:\GPT-SoVITS-data\kizuna\wavs\default.wav",
                prompt_text="早安，今天也要加油哦。",
                prompt_lang="zh",
            ),
            text_lang="zh",
            gpt_weights_path=r"D:\TTS\weights\kizuna.ckpt",
            sovits_weights_path=r"D:\TTS\weights\kizuna.pth",
            emotion_refs={
                "happy": GptSovitsReferenceAudio(
                    ref_audio_path=r"D:\GPT-SoVITS-data\kizuna\wavs\happy.wav",
                    prompt_text="太好啦！",
                    prompt_lang="zh",
                ),
            },
        ),
        enabled=enabled,
        speed=speed,
    )


class TestSQLiteTtsStore:
    @pytest.mark.asyncio
    async def test_migration_is_idempotent_and_voice_profile_crud(self, tmp_path: Path) -> None:
        db = SQLiteDatabase(tmp_path / "tts.db")
        await db.open()
        try:
            await migrate_tts(db)
            await migrate_tts(db)

            store = SQLiteTtsStore(db)
            assert await store.get_voice_profile("kizuna") is None

            first_cmd = _sample_gptsovits_command(speed=1.0, enabled=True)
            saved = await store.save_voice_profile("kizuna", first_cmd)
            assert saved.character_id == "kizuna"
            assert saved.provider is TtsProvider.GPT_SOVITS
            assert saved.enabled is True
            assert saved.speed == 1.0
            assert saved.config_fingerprint == first_cmd.config_fingerprint()

            loaded = await store.get_voice_profile("kizuna")
            assert loaded == saved

            # 覆盖更新应保留原 created_at，并刷新 speed、provider_config 与指纹
            second_cmd = SaveVoiceProfileCommand(
                provider=TtsProvider.STUB,
                provider_config=StubVoiceConfig(voice_label="kizuna-stub"),
                enabled=False,
                speed=1.25,
            )
            updated = await store.save_voice_profile("kizuna", second_cmd)
            assert updated.created_at == saved.created_at
            assert updated.updated_at >= saved.updated_at
            assert updated.provider is TtsProvider.STUB
            assert updated.enabled is False
            assert updated.speed == 1.25
            assert updated.config_fingerprint != saved.config_fingerprint

            assert await store.delete_voice_profile("kizuna") is True
            assert await store.delete_voice_profile("kizuna") is False
            assert await store.get_voice_profile("kizuna") is None
        finally:
            await db.close()

    @pytest.mark.asyncio
    async def test_audio_cache_crud_touch_and_character_cleanup(self, tmp_path: Path) -> None:
        db = SQLiteDatabase(tmp_path / "tts_cache.db")
        await db.open()
        try:
            await migrate_tts(db)
            store = SQLiteTtsStore(db)

            t0 = datetime.now(timezone.utc) - timedelta(minutes=5)
            key1 = AudioCacheRecord.build_cache_key(
                message_id="msg-1",
                speech_text="早安",
                emotion="happy",
                config_fingerprint="fp-1",
            )
            key2 = AudioCacheRecord.build_cache_key(
                message_id="msg-2",
                speech_text="晚安",
                emotion=None,
                config_fingerprint="fp-1",
            )
            key_other = AudioCacheRecord.build_cache_key(
                message_id="msg-3",
                speech_text="你好",
                emotion=None,
                config_fingerprint="fp-2",
            )

            rec1 = AudioCacheRecord(
                cache_key=key1,
                message_id="msg-1",
                character_id="kizuna",
                provider=TtsProvider.GPT_SOVITS,
                speech_text="早安",
                emotion="happy",
                media_type="audio/wav",
                relative_path=f"kizuna/{key1}.wav",
                byte_size=4096,
                created_at=t0,
                last_accessed_at=t0,
            )
            rec2 = AudioCacheRecord(
                cache_key=key2,
                message_id="msg-2",
                character_id="kizuna",
                provider=TtsProvider.GPT_SOVITS,
                speech_text="晚安",
                emotion=None,
                media_type="audio/wav",
                relative_path=f"kizuna/{key2}.wav",
                byte_size=2048,
                created_at=t0,
                last_accessed_at=t0,
            )
            rec_other = AudioCacheRecord(
                cache_key=key_other,
                message_id="msg-3",
                character_id="rin",
                provider=TtsProvider.STUB,
                speech_text="你好",
                emotion=None,
                media_type="audio/wav",
                relative_path=f"rin/{key_other}.wav",
                byte_size=1024,
                created_at=t0,
                last_accessed_at=t0,
            )

            await store.save_audio_cache(rec1)
            await store.save_audio_cache(rec2)
            await store.save_audio_cache(rec_other)

            loaded = await store.get_audio_cache(key1)
            assert loaded == rec1

            # 刷新最近访问时间
            assert await store.touch_audio_cache(key1) is True
            assert await store.touch_audio_cache("missing-key") is False
            touched = await store.get_audio_cache(key1)
            assert touched is not None
            assert touched.last_accessed_at > t0

            # 单条删除
            assert await store.delete_audio_cache(key2) is True
            assert await store.get_audio_cache(key2) is None

            # 按角色批量清理只影响目标角色，并返回其相对路径
            removed_paths = await store.delete_character_audio_caches("kizuna")
            assert removed_paths == [f"kizuna/{key1}.wav"]
            assert await store.get_audio_cache(key1) is None
            assert await store.get_audio_cache(key_other) == rec_other
        finally:
            await db.close()


class TestLocalAudioStorage:
    @pytest.mark.asyncio
    async def test_atomic_write_read_overwrite_and_delete(self, tmp_path: Path) -> None:
        storage = LocalAudioStorage(tmp_path / "tts_cache")

        relative_path = await storage.save_audio("kizuna", "cache_key_1", ".WAV", b"RIFF-v1")
        assert relative_path == "kizuna/cache_key_1.wav"
        assert await storage.read_audio(relative_path) == b"RIFF-v1"

        # 确认没有残留 .tmp 临时文件
        files = list((tmp_path / "tts_cache" / "kizuna").iterdir())
        assert [f.name for f in files] == ["cache_key_1.wav"]

        # 覆盖写入依然原子且内容更新
        await storage.save_audio("kizuna", "cache_key_1", "wav", b"RIFF-v2-longer")
        assert await storage.read_audio(relative_path) == b"RIFF-v2-longer"

        assert await storage.delete_audio(relative_path) is True
        assert await storage.delete_audio(relative_path) is False
        assert await storage.read_audio(relative_path) is None

    @pytest.mark.asyncio
    async def test_missing_or_empty_file_returns_none(self, tmp_path: Path) -> None:
        storage = LocalAudioStorage(tmp_path / "tts_cache")
        assert await storage.read_audio("kizuna/missing.wav") is None

        corrupted = tmp_path / "tts_cache" / "kizuna" / "empty.wav"
        corrupted.parent.mkdir(parents=True, exist_ok=True)
        corrupted.write_bytes(b"")
        assert await storage.read_audio("kizuna/empty.wav") is None

    @pytest.mark.asyncio
    async def test_rejects_path_traversal_and_invalid_segments(self, tmp_path: Path) -> None:
        storage = LocalAudioStorage(tmp_path / "tts_cache")

        with pytest.raises(ValueError, match="非法"):
            await storage.save_audio("../escape", "k1", "wav", b"data")

        with pytest.raises(ValueError, match="越界"):
            await storage.read_audio("../outside.wav")

        with pytest.raises(ValueError, match="音频内容不能为空"):
            await storage.save_audio("kizuna", "k1", "wav", b"")
