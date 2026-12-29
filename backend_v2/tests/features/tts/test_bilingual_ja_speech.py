"""验证日语语音双语提示词切换、回复解析与 TTS 选词逻辑。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from contracts.conversation import MessageRecord
from contracts.tts import (
    GptSovitsReferenceAudio,
    GptSovitsVoiceConfig,
    QwenCloudVoiceConfig,
    SaveVoiceProfileCommand,
    StyleBertVits2VoiceConfig,
    TtsProvider,
)
from features.reply.domain.reply_input import CharacterMaterial, HistoryMessage
from features.reply.input_processor import ReplyInputProcessor
from features.reply.output_parser import ReplyOutputParser
from features.reply.prompts import JAPANESE_SPEECH_OUTPUT_NOTE, REPLY_ANCHOR, REPLY_ANCHOR_JAPANESE
from features.tts import migrate as migrate_tts
from features.tts.config import TtsConfig
from features.tts.domain.synthesis import SynthesisRequest, SynthesizedAudio
from features.tts.input_processor import TtsInputProcessor
from features.tts.local_audio_storage import LocalAudioStorage
from features.tts.speech_service import SpeechService
from features.tts.synthesizer import TtsSynthesizer
from features.tts.tts_store_sqlite import SQLiteTtsStore
from features.tts.voice_profile_service import VoiceProfileService
from infrastructure.sqlite import SQLiteDatabase


CARD_WITH_TWO_EXAMPLES = """## 身份
你是深海小鲸鱼。

## 固定示例
仅作中文示例。
### 示例1
{{user}}：早安
小鲸鱼：{"response_zh":"早安呀主人！","visual":{"pose_name":"站姿","expression_name":"开心"}}

## 日语固定示例
仅作日语配音双语示例。
### 示例1
{{user}}：早安
小鲸鱼：{"response_zh":"早安呀主人！","response_ja":"おはよう、ご主人様！","visual":{"pose_name":"站姿","expression_name":"开心"}}
"""


class _RecordingSynthesizer(TtsSynthesizer):
    def __init__(self, provider: TtsProvider) -> None:
        self._provider = provider
        self.received_texts: list[str] = []

    @property
    def provider(self) -> TtsProvider:
        return self._provider

    @property
    def display_name(self) -> str:
        return "Recording"

    @property
    def is_local(self) -> bool:
        return True

    async def synthesize(self, request: SynthesisRequest) -> SynthesizedAudio:
        self.received_texts.append(request.speech_text)
        return SynthesizedAudio(audio_bytes=b"RIFF-test", media_type="audio/wav", file_extension="wav")

    async def health_check(self) -> bool:
        return True


def _material(speech_language: str) -> CharacterMaterial:
    return CharacterMaterial(
        character_name="小鲸鱼",
        user_appellation="主人",
        card=CARD_WITH_TWO_EXAMPLES,
        system_prompt="系统提示词正文。",
        poses=("站姿",),
        expressions=("开心",),
        default_pose="站姿",
        default_expression="开心",
        speech_language=speech_language,
    )


def test_reply_input_switches_prompts_and_examples_by_speech_language() -> None:
    zh_messages = ReplyInputProcessor.build_messages(
        _material("zh"),
        history=(),
        current_input=(HistoryMessage("user", "你好"),),
    )
    zh_joined = "\n".join(msg.content for msg in zh_messages)
    assert REPLY_ANCHOR in zh_joined
    assert JAPANESE_SPEECH_OUTPUT_NOTE not in zh_joined
    assert "おはよう、ご主人様！" not in zh_joined
    assert "早安呀主人！" in zh_joined

    ja_messages = ReplyInputProcessor.build_messages(
        _material("ja"),
        history=(),
        current_input=(HistoryMessage("user", "你好"),),
    )
    ja_joined = "\n".join(msg.content for msg in ja_messages)
    assert REPLY_ANCHOR_JAPANESE in ja_joined
    assert JAPANESE_SPEECH_OUTPUT_NOTE in ja_joined
    assert "おはよう、ご主人様！" in ja_joined
    assert "仅作中文示例" not in ja_joined


def test_output_parser_reads_optional_response_ja() -> None:
    material = _material("ja")
    raw_bilingual = json.dumps(
        {
            "response_zh": "欢迎回来！",
            "response_ja": "おかえりなさい！",
            "visual": {"pose_name": "站姿", "expression_name": "开心"},
        },
        ensure_ascii=False,
    )
    draft = ReplyOutputParser.read_reply(raw_bilingual, material, finish_reason="stop")
    assert draft.content == "欢迎回来！"
    assert draft.response_ja == "おかえりなさい！"

    # 缺少 response_ja 时仍正常保留中文正文，不报错
    raw_zh_only = json.dumps(
        {"response_zh": "欢迎回来！", "visual": {"pose_name": "站姿", "expression_name": "开心"}},
        ensure_ascii=False,
    )
    draft_zh = ReplyOutputParser.read_reply(raw_zh_only, material, finish_reason="stop")
    assert draft_zh.content == "欢迎回来！"
    assert draft_zh.response_ja is None


@pytest.mark.asyncio
async def test_voice_profile_language_and_speech_service_text_selection(tmp_path: Path) -> None:
    db = SQLiteDatabase(tmp_path / "tts_bilingual.db")
    await db.open()
    try:
        await migrate_tts(db)
        store = SQLiteTtsStore(db)
        storage = LocalAudioStorage(tmp_path / "cache")
        profile_service = VoiceProfileService(store, storage)

        # 1. 未配置音色时返回 None
        assert await profile_service.get_speech_language("char_ja") is None

        # 2. 配置 GPT-SoVITS 日语语音（本间心铃 v2Pro）
        await profile_service.save_voice_profile(
            "char_ja",
            SaveVoiceProfileCommand(
                provider=TtsProvider.GPT_SOVITS,
                provider_config=GptSovitsVoiceConfig(
                    default_reference=GptSovitsReferenceAudio(
                        ref_audio_path="ref_misuzu.wav",
                        prompt_text="はい。",
                        prompt_lang="ja",
                    ),
                    text_lang="ja",
                ),
            ),
        )
        assert await profile_service.get_speech_language("char_ja") == "ja"

        # 3. 配置 SBV2 日语语音
        await profile_service.save_voice_profile(
            "char_sbv2",
            SaveVoiceProfileCommand(
                provider=TtsProvider.STYLE_BERT_VITS2,
                provider_config=StyleBertVits2VoiceConfig(model_name="kizuna", language="JP"),
            ),
        )
        assert await profile_service.get_speech_language("char_sbv2") == "ja"

        # 4. 配置云端 Qwen 中文语音
        await profile_service.save_voice_profile(
            "char_zh",
            SaveVoiceProfileCommand(
                provider=TtsProvider.QWEN_CLOUD,
                provider_config=QwenCloudVoiceConfig(),
            ),
        )
        assert await profile_service.get_speech_language("char_zh") == "zh"

        # 5. 验证 SpeechService：日语角色优先念 response_ja，中文角色念 content
        messages = {
            "msg_ja": MessageRecord(
                message_id="msg_ja",
                conversation_id="conv_1",
                character_id="char_ja",
                role="character",
                content="欢迎回来呀！",
                response_ja="おかえりなさい！",
            ),
            "msg_ja_fallback": MessageRecord(
                message_id="msg_ja_fallback",
                conversation_id="conv_1",
                character_id="char_ja",
                role="character",
                content="旧消息没有日语",
                response_ja=None,
            ),
            "msg_zh": MessageRecord(
                message_id="msg_zh",
                conversation_id="conv_2",
                character_id="char_zh",
                role="character",
                content="欢迎回来呀！",
                response_ja="おかえりなさい！",
            ),
        }

        async def read_msg(mid: str) -> MessageRecord | None:
            return messages.get(mid)

        gsv_rec = _RecordingSynthesizer(TtsProvider.GPT_SOVITS)
        qwen_rec = _RecordingSynthesizer(TtsProvider.QWEN_CLOUD)
        speech_service = SpeechService(
            TtsConfig(enabled=True),
            store,
            storage,
            TtsInputProcessor(),
            {TtsProvider.GPT_SOVITS: gsv_rec, TtsProvider.QWEN_CLOUD: qwen_rec},
            read_message=read_msg,
        )

        res_ja = await speech_service.synthesize_message("msg_ja")
        assert res_ja.has_audio
        assert gsv_rec.received_texts == ["おかえりなさい！"]

        res_fb = await speech_service.synthesize_message("msg_ja_fallback")
        assert res_fb.has_audio
        assert gsv_rec.received_texts == ["おかえりなさい！", "旧消息没有日语"]

        res_zh = await speech_service.synthesize_message("msg_zh")
        assert res_zh.has_audio
        assert qwen_rec.received_texts == ["欢迎回来呀！"]
    finally:
        await db.close()
