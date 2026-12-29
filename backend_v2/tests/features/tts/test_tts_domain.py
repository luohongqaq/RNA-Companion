from __future__ import annotations

from datetime import datetime, timezone

import pytest

from contracts.tts import (
    CharacterVoiceProfile,
    GptSovitsReferenceAudio,
    GptSovitsVoiceConfig,
    SaveVoiceProfileCommand,
    SpeechAudioResult,
    SpeechSkipReason,
    StubVoiceConfig,
    TtsProvider,
    compute_voice_config_fingerprint,
    parse_provider_config,
)
from features.tts.config import TtsConfig
from features.tts.domain import (
    AudioCacheRecord,
    SynthesisRequest,
    SynthesizedAudio,
)
from features.tts.input_processor import TtsInputProcessor


def _sample_gptsovits_config() -> GptSovitsVoiceConfig:
    return GptSovitsVoiceConfig(
        default_reference=GptSovitsReferenceAudio(
            ref_audio_path=r"D:\GPT-SoVITS-data\kizuna\wavs\default.wav",
            prompt_text="早安，今天也要加油哦。",
            prompt_lang="zh",
        ),
        text_lang="zh",
        gpt_weights_path=r"D:\TTS\weights\kizuna.ckpt",
        sovits_weights_path=r"D:\TTS\weights\kizuna.pth",
        emotion_refs={
            "Happy": GptSovitsReferenceAudio(
                ref_audio_path=r"D:\GPT-SoVITS-data\kizuna\wavs\happy.wav",
                prompt_text="太好啦！我好开心！",
                prompt_lang="zh",
            ),
        },
    )


class TestTtsConfig:
    def test_defaults_and_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("RNA_V2_TTS_ENABLED", raising=False)
        monkeypatch.delenv("RNA_V2_TTS_STUB", raising=False)
        monkeypatch.delenv("RNA_V2_TTS_GPT_SOVITS_BASE_URL", raising=False)
        monkeypatch.delenv("RNA_V2_TTS_STRIP_PARENTHETICAL", raising=False)

        default_config = TtsConfig.from_env(env_file=None)
        assert default_config.enabled is False
        assert default_config.stub is False
        assert default_config.gpt_sovits_base_url == "http://127.0.0.1:9880"
        assert default_config.strip_parenthetical is False
        assert default_config.max_text_length == 2000

        monkeypatch.setenv("RNA_V2_TTS_ENABLED", "true")
        monkeypatch.setenv("RNA_V2_TTS_GPT_SOVITS_BASE_URL", "http://127.0.0.1:9881/ ")
        monkeypatch.setenv("RNA_V2_TTS_GPT_SOVITS_TIMEOUT_SECONDS", "45.5")
        monkeypatch.setenv("RNA_V2_TTS_STRIP_PARENTHETICAL", "true")
        monkeypatch.setenv("RNA_V2_TTS_MAX_TEXT_LENGTH", "800")

        overridden = TtsConfig.from_env(env_file=None)
        assert overridden.enabled is True
        assert overridden.gpt_sovits_base_url == "http://127.0.0.1:9881"
        assert overridden.gpt_sovits_timeout_seconds == 45.5
        assert overridden.strip_parenthetical is True
        assert overridden.max_text_length == 800

    def test_rejects_empty_base_url(self) -> None:
        with pytest.raises(ValueError, match="服务地址不能为空"):
            TtsConfig(gpt_sovits_base_url="   ")


class TestTtsContracts:
    def test_gptsovits_emotion_fallback_and_roundtrip(self) -> None:
        config = _sample_gptsovits_config()
        # 大小写不敏感命中情绪参考音频
        assert config.resolve_reference("HAPPY").ref_audio_path.endswith("happy.wav")
        # 未配置情绪或 None 时平滑回退默认参考音频
        assert config.resolve_reference("sad").ref_audio_path.endswith("default.wav")
        assert config.resolve_reference(None).ref_audio_path.endswith("default.wav")

        restored = parse_provider_config(TtsProvider.GPT_SOVITS, config.to_dict())
        assert restored == config

    def test_voice_config_validation_and_fingerprint(self) -> None:
        config = _sample_gptsovits_config()
        fp_default = compute_voice_config_fingerprint(TtsProvider.GPT_SOVITS, 1.0, config)
        fp_faster = compute_voice_config_fingerprint(TtsProvider.GPT_SOVITS, 1.15, config)
        assert fp_default != fp_faster

        cmd_enabled = SaveVoiceProfileCommand(
            provider=TtsProvider.GPT_SOVITS,
            provider_config=config,
            enabled=True,
            speed=1.0,
        )
        cmd_disabled = SaveVoiceProfileCommand(
            provider=TtsProvider.GPT_SOVITS,
            provider_config=config,
            enabled=False,
            speed=1.0,
        )
        # enabled 开关不影响发声指纹
        assert cmd_enabled.config_fingerprint() == cmd_disabled.config_fingerprint() == fp_default

        with pytest.raises(ValueError, match="必须提供 GptSovitsVoiceConfig"):
            SaveVoiceProfileCommand(
                provider=TtsProvider.GPT_SOVITS,
                provider_config=StubVoiceConfig(),
            )

        with pytest.raises(ValueError, match="0.5 到 2.0"):
            SaveVoiceProfileCommand(
                provider=TtsProvider.STUB,
                provider_config=StubVoiceConfig(),
                speed=2.5,
            )

    def test_speech_audio_result_invariants(self) -> None:
        ready = SpeechAudioResult(
            audio_bytes=b"RIFFdemo",
            media_type="audio/wav",
            provider=TtsProvider.STUB,
            speech_text="你好",
            cache_hit=False,
        )
        assert ready.has_audio is True

        skipped = SpeechAudioResult(skip_reason=SpeechSkipReason.EMPTY_SPEECH_TEXT)
        assert skipped.has_audio is False

        with pytest.raises(ValueError, match="不能携带音频字节"):
            SpeechAudioResult(
                audio_bytes=b"abc",
                skip_reason=SpeechSkipReason.TTS_DISABLED,
            )

        with pytest.raises(ValueError, match="非空音频字节"):
            SpeechAudioResult(media_type="audio/wav", provider=TtsProvider.STUB)

    def test_character_voice_profile_validation(self) -> None:
        now = datetime.now(timezone.utc)
        profile = CharacterVoiceProfile(
            character_id="kizuna",
            provider=TtsProvider.STUB,
            enabled=True,
            speed=1.0,
            provider_config=StubVoiceConfig(voice_label="kizuna"),
            config_fingerprint="abc123",
            created_at=now,
            updated_at=now,
        )
        assert profile.character_id == "kizuna"


class TestTtsInputProcessor:
    def test_strips_emoji_and_extra_whitespace_while_keeping_monologue_by_default(self) -> None:
        processor = TtsInputProcessor()
        raw_text = (
            "  早安呀！✨  \n\n"
            "今天也要元气满满哦 😊\n"
            "（小声嘀咕：其实我也舍不得你下线呢）"
        )
        cleaned = processor.prepare_speech_text(raw_text)
        assert cleaned == (
            "早安呀！\n"
            "今天也要元气满满哦\n"
            "（小声嘀咕：其实我也舍不得你下线呢）"
        )

    def test_strip_parenthetical_when_enabled(self) -> None:
        processor = TtsInputProcessor(strip_parenthetical=True)
        raw_text = "（轻轻叹了口气）没关系啦，(微笑)明天再继续就好。"
        assert processor.prepare_speech_text(raw_text) == "没关系啦，明天再继续就好。"

    @pytest.mark.parametrize(
        "raw_text",
        [
            "",
            "   \n\t  ",
            "😊🎉✨",
            "……？！",
        ],
    )
    def test_returns_none_when_no_speakable_text_remains(self, raw_text: str) -> None:
        processor = TtsInputProcessor()
        assert processor.prepare_speech_text(raw_text) is None

    def test_truncates_at_sentence_boundary_when_over_limit(self) -> None:
        processor = TtsInputProcessor(max_text_length=20)
        text = "今天天气真不错。我们一起去散步吧！回来再喝杯热茶。"
        cleaned = processor.prepare_speech_text(text)
        assert cleaned == "今天天气真不错。我们一起去散步吧！"
        assert len(cleaned) <= 20

    def test_hard_truncates_when_no_sentence_boundary_in_second_half(self) -> None:
        processor = TtsInputProcessor(max_text_length=10)
        text = "一二三四五六七八九十十一十二"
        cleaned = processor.prepare_speech_text(text)
        assert cleaned == "一二三四五六七八九十"


class TestSynthesisAndCacheDomain:
    def test_synthesis_request_and_audio_validation(self) -> None:
        request = SynthesisRequest(
            speech_text="  早安！ ",
            provider=TtsProvider.STUB,
            provider_config=StubVoiceConfig(),
            speed=1.1,
            emotion=" Happy ",
        )
        assert request.speech_text == "早安！"
        assert request.emotion == "happy"

        audio = SynthesizedAudio(
            audio_bytes=b"RIFF1234",
            media_type="audio/wav",
            file_extension=".WAV",
        )
        assert audio.file_extension == "wav"
        assert audio.byte_size == 8

    def test_cache_key_changes_with_any_relevant_input(self) -> None:
        base_key = AudioCacheRecord.build_cache_key(
            message_id="msg-1",
            speech_text="早安",
            emotion="Happy",
            config_fingerprint="fp-1",
        )
        same_key_diff_case = AudioCacheRecord.build_cache_key(
            message_id="msg-1",
            speech_text="早安",
            emotion="happy",
            config_fingerprint="fp-1",
        )
        assert base_key == same_key_diff_case

        diff_fp = AudioCacheRecord.build_cache_key(
            message_id="msg-1",
            speech_text="早安",
            emotion="happy",
            config_fingerprint="fp-2",
        )
        diff_emotion = AudioCacheRecord.build_cache_key(
            message_id="msg-1",
            speech_text="早安",
            emotion="sad",
            config_fingerprint="fp-1",
        )
        diff_message = AudioCacheRecord.build_cache_key(
            message_id="msg-2",
            speech_text="早安",
            emotion="happy",
            config_fingerprint="fp-1",
        )
        assert len({base_key, diff_fp, diff_emotion, diff_message}) == 4

    def test_audio_cache_record(self) -> None:
        now = datetime.now(timezone.utc)
        record = AudioCacheRecord(
            cache_key="k1",
            message_id="msg-1",
            character_id="kizuna",
            provider=TtsProvider.GPT_SOVITS,
            speech_text="你好呀",
            emotion="smile",
            media_type="audio/wav",
            relative_path="kizuna/k1.wav",
            byte_size=1024,
            created_at=now,
            last_accessed_at=now,
        )
        assert record.byte_size == 1024
