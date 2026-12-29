from __future__ import annotations

import asyncio
import io
import json
import wave

import httpx
import pytest

from contracts.tts import (
    GptSovitsReferenceAudio,
    GptSovitsVoiceConfig,
    QwenCloudVoiceConfig,
    StubVoiceConfig,
    StyleBertVits2VoiceConfig,
    TtsProvider,
    parse_provider_config,
)
from features.tts.config import TtsConfig
from features.tts.domain import SynthesisRequest
from features.tts.providers import (
    GptSovitsSynthesizer,
    QwenCloudSynthesizer,
    StubTtsSynthesizer,
    StyleBertVits2Synthesizer,
)
from shared.errors import InvalidInputError, ServiceUnavailable, TemporaryFailure


def _voice_config(
    *,
    gpt_weights: str | None = r"D:\TTS\weights\kizuna.ckpt",
    sovits_weights: str | None = r"D:\TTS\weights\kizuna.pth",
    default_ref: str = r"D:\GPT-SoVITS-data\kizuna\wavs\default.wav",
    happy_ref: str = r"D:\GPT-SoVITS-data\kizuna\wavs\happy.wav",
) -> GptSovitsVoiceConfig:
    return GptSovitsVoiceConfig(
        default_reference=GptSovitsReferenceAudio(
            ref_audio_path=default_ref,
            prompt_text="早安，今天也要加油哦。",
            prompt_lang="zh",
        ),
        text_lang="zh",
        gpt_weights_path=gpt_weights,
        sovits_weights_path=sovits_weights,
        emotion_refs={
            "happy": GptSovitsReferenceAudio(
                ref_audio_path=happy_ref,
                prompt_text="太好啦！",
                prompt_lang="zh",
            ),
        },
    )


def _wav(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, 2, 32000, 0, "NONE", ""))
        audio.writeframes(pcm)
    return buffer.getvalue()


class TestGptSovitsSynthesizer:
    @pytest.mark.asyncio
    async def test_dynamic_stream_rebuilds_wav_after_split_samples(self) -> None:
        received = []

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                header = _wav(b"")
                yield header[:7]
                yield header[7:] + b"abc"
                assert received == [(32000, b"ab")]
                yield b"d"

        async def handler(request):
            assert json.loads(request.content)["streaming_mode"] == 2
            return httpx.Response(200, stream=Stream())

        async with httpx.AsyncClient(base_url="http://tts", transport=httpx.MockTransport(handler)) as client:
            synth = GptSovitsSynthesizer("http://tts", http_client=client)
            request = SynthesisRequest(
                speech_text="你好，今天好吗", provider=TtsProvider.GPT_SOVITS,
                provider_config=_voice_config(gpt_weights=None, sovits_weights=None),
            )
            result = await synth.synthesize_stream(request, lambda rate, data: received.append((rate, data)))
            assert received == [(32000, b"ab"), (32000, b"cd")]
            assert result.audio_bytes == _wav(b"abcd")

    @pytest.mark.asyncio
    async def test_caches_weights_and_resolves_emotion_reference(self) -> None:
        calls: list[tuple[str, str, dict | None]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path in ("/set_gpt_weights", "/set_sovits_weights"):
                calls.append((request.method, request.url.path, dict(request.url.params)))
                return httpx.Response(200, text="success")
            if request.url.path == "/tts":
                payload = json.loads(request.content.decode("utf-8"))
                calls.append((request.method, request.url.path, payload))
                return httpx.Response(200, content=_wav(b"ab"), headers={"content-type": "audio/wav"})
            return httpx.Response(404)

        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:9880",
            transport=httpx.MockTransport(handler),
        ) as client:
            synthesizer = GptSovitsSynthesizer("http://127.0.0.1:9880", http_client=client)
            config = _voice_config()

            # 首次合成：触发 GPT + SoVITS 权重切换，并命中 happy 情绪参考音频
            first = await synthesizer.synthesize(
                SynthesisRequest(
                    speech_text="太好了！",
                    provider=TtsProvider.GPT_SOVITS,
                    provider_config=config,
                    speed=1.1,
                    emotion="HAPPY",
                )
            )
            assert first.audio_bytes == _wav(b"ab")
            assert first.media_type == "audio/wav"
            assert first.file_extension == "wav"

            # 同角色第二次合成：跳过权重切换，未配置情绪回退 default 参考音频
            second = await synthesizer.synthesize(
                SynthesisRequest(
                    speech_text="没关系啦。",
                    provider=TtsProvider.GPT_SOVITS,
                    provider_config=config,
                    speed=1.0,
                    emotion="sad",
                )
            )
            assert second.audio_bytes == _wav(b"ab")

        assert [item[1] for item in calls] == [
            "/set_gpt_weights",
            "/set_sovits_weights",
            "/tts",
            "/tts",
        ]
        assert calls[2][2]["ref_audio_path"].endswith("happy.wav")
        assert calls[2][2]["speed_factor"] == 1.1
        assert calls[3][2]["ref_audio_path"].endswith("default.wav")

    @pytest.mark.asyncio
    async def test_serializes_cross_character_weight_switching_with_lock(self) -> None:
        events: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/set_gpt_weights":
                weights = request.url.params["weights_path"]
                events.append(f"gpt:{weights}")
                await asyncio.sleep(0.02)
                return httpx.Response(200, text="success")
            if request.url.path == "/set_sovits_weights":
                weights = request.url.params["weights_path"]
                events.append(f"sovits:{weights}")
                return httpx.Response(200, text="success")
            if request.url.path == "/tts":
                payload = json.loads(request.content.decode("utf-8"))
                events.append(f"tts:{payload['text']}")
                await asyncio.sleep(0.02)
                return httpx.Response(200, content=_wav(b"ok"), headers={"content-type": "audio/wav"})
            return httpx.Response(404)

        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:9880",
            transport=httpx.MockTransport(handler),
        ) as client:
            synthesizer = GptSovitsSynthesizer("http://127.0.0.1:9880", http_client=client)
            req_a = SynthesisRequest(
                speech_text="A",
                provider=TtsProvider.GPT_SOVITS,
                provider_config=_voice_config(gpt_weights="a.ckpt", sovits_weights="a.pth"),
            )
            req_b = SynthesisRequest(
                speech_text="B",
                provider=TtsProvider.GPT_SOVITS,
                provider_config=_voice_config(gpt_weights="b.ckpt", sovits_weights="b.pth"),
            )

            await asyncio.gather(synthesizer.synthesize(req_a), synthesizer.synthesize(req_b))

        # 无论 A 或 B 谁先拿到锁，都必须完整执行完自己的 3 步，不允许交叉穿插
        assert events in (
            ["gpt:a.ckpt", "sovits:a.pth", "tts:A", "gpt:b.ckpt", "sovits:b.pth", "tts:B"],
            ["gpt:b.ckpt", "sovits:b.pth", "tts:B", "gpt:a.ckpt", "sovits:a.pth", "tts:A"],
        )

    @pytest.mark.asyncio
    async def test_error_mapping_and_weight_cache_reset_on_disconnect(self) -> None:
        mode = {"state": "400"}
        gpt_switch_count = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal gpt_switch_count
            if request.url.path == "/set_gpt_weights":
                gpt_switch_count += 1
                if mode["state"] == "timeout":
                    raise httpx.ReadTimeout("timed out")
                return httpx.Response(200, text="success")
            if request.url.path == "/set_sovits_weights":
                return httpx.Response(200, text="success")
            if request.url.path == "/tts":
                if mode["state"] == "400":
                    return httpx.Response(400, json={"message": "tts failed", "Exception": "ref not found"})
                if mode["state"] == "500":
                    return httpx.Response(500, text="internal error")
                if mode["state"] == "connect_error":
                    raise httpx.ConnectError("connection refused")
                if mode["state"] == "empty":
                    return httpx.Response(200, content=b"", headers={"content-type": "audio/wav"})
                return httpx.Response(200, content=_wav(b"ok"), headers={"content-type": "audio/wav"})
            return httpx.Response(404)

        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:9880",
            transport=httpx.MockTransport(handler),
        ) as client:
            synthesizer = GptSovitsSynthesizer("http://127.0.0.1:9880", http_client=client)
            req = SynthesisRequest(
                speech_text="测试",
                provider=TtsProvider.GPT_SOVITS,
                provider_config=_voice_config(),
            )

            with pytest.raises(InvalidInputError, match="ref not found"):
                await synthesizer.synthesize(req)

            mode["state"] = "500"
            with pytest.raises(TemporaryFailure, match="HTTP 500"):
                await synthesizer.synthesize(req)

            mode["state"] = "empty"
            with pytest.raises(TemporaryFailure, match="空音频"):
                await synthesizer.synthesize(req)

            # 此时前面已成功切过一次权重，记数应仍为 1
            assert gpt_switch_count == 1

            # 断连后自动清空权重缓存
            mode["state"] = "connect_error"
            with pytest.raises(TemporaryFailure, match="无法连接"):
                await synthesizer.synthesize(req)

            # 服务恢复后应重新触发一次权重切换（记数变为 2）
            mode["state"] = "ok"
            result = await synthesizer.synthesize(req)
            assert result.audio_bytes == _wav(b"ok")
            assert gpt_switch_count == 2

    @pytest.mark.asyncio
    async def test_health_check_returns_boolean_without_raising(self) -> None:
        online = {"ok": True}

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/openapi.json":
                if online["ok"]:
                    return httpx.Response(200, json={"openapi": "3.1.0"})
                raise httpx.ConnectError("down")
            return httpx.Response(404)

        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:9880",
            transport=httpx.MockTransport(handler),
        ) as client:
            synthesizer = GptSovitsSynthesizer("http://127.0.0.1:9880", http_client=client)
            assert await synthesizer.health_check() is True

            online["ok"] = False
            assert await synthesizer.health_check() is False


class TestStubTtsSynthesizer:
    @pytest.mark.asyncio
    async def test_produces_valid_playable_wav(self) -> None:
        synthesizer = StubTtsSynthesizer()
        assert await synthesizer.health_check() is True

        audio = await synthesizer.synthesize(
            SynthesisRequest(
                speech_text="你好呀",
                provider=TtsProvider.STUB,
                provider_config=StubVoiceConfig(),
            )
        )
        assert audio.media_type == "audio/wav"
        assert audio.file_extension == "wav"

        with wave.open(io.BytesIO(audio.audio_bytes), "rb") as wav_file:
            assert wav_file.getnchannels() == 1
            assert wav_file.getsampwidth() == 2
            assert wav_file.getframerate() == 22050
            assert wav_file.getnframes() > 0


class TestStyleBertVits2Synthesizer:
    @pytest.mark.asyncio
    async def test_synthesizes_with_emotion_style_and_speed_conversion(self) -> None:
        captured: list[dict[str, str]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/models/info":
                return httpx.Response(200, json={"0": {"model_name": "kizuna"}})
            if request.url.path == "/voice":
                captured.append(dict(request.url.params))
                return httpx.Response(200, content=b"RIFF-sbv2", headers={"content-type": "audio/wav"})
            return httpx.Response(404)

        config = StyleBertVits2VoiceConfig(
            model_name="kizuna",
            speaker_name="kizuna",
            language="JP",
            default_style="Neutral",
            emotion_styles={"happy": "e031_laugh", "smile": "e020_smile"},
        )
        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:5000",
            transport=httpx.MockTransport(handler),
        ) as client:
            synth = StyleBertVits2Synthesizer("http://127.0.0.1:5000", http_client=client)
            assert await synth.health_check() is True

            audio = await synth.synthesize(
                SynthesisRequest(
                    speech_text="おはようございますっ！",
                    provider=TtsProvider.STYLE_BERT_VITS2,
                    provider_config=config,
                    speed=1.25,
                    emotion="HAPPY",
                )
            )
            assert audio.audio_bytes == b"RIFF-sbv2"
            assert audio.media_type == "audio/wav"

            # 未配置情绪回退 default_style
            await synth.synthesize(
                SynthesisRequest(
                    speech_text="こんにちは",
                    provider=TtsProvider.STYLE_BERT_VITS2,
                    provider_config=config,
                    speed=1.0,
                    emotion="unknown",
                )
            )

        assert captured[0]["model_name"] == "kizuna"
        assert captured[0]["style"] == "e031_laugh"
        assert captured[0]["length"] == "0.8"
        assert captured[1]["style"] == "Neutral"
        assert captured[1]["length"] == "1.0"

    @pytest.mark.asyncio
    async def test_maps_http_422_and_connection_errors(self) -> None:
        state = {"mode": "422"}

        async def handler(request: httpx.Request) -> httpx.Response:
            if state["mode"] == "422":
                return httpx.Response(422, json={"detail": [{"msg": "style=bad not found"}]})
            raise httpx.ConnectError("down")

        config = StyleBertVits2VoiceConfig(model_name="kizuna")
        req = SynthesisRequest(
            speech_text="テスト",
            provider=TtsProvider.STYLE_BERT_VITS2,
            provider_config=config,
        )
        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:5000",
            transport=httpx.MockTransport(handler),
        ) as client:
            synth = StyleBertVits2Synthesizer("http://127.0.0.1:5000", http_client=client)
            with pytest.raises(InvalidInputError, match="style=bad not found"):
                await synth.synthesize(req)

            state["mode"] = "down"
            assert await synth.health_check() is False
            with pytest.raises(TemporaryFailure, match="无法连接"):
                await synth.synthesize(req)


class TestQwenCloudSynthesizer:
    def test_empty_provider_config_defaults_to_qwen_audio_31_flash(self) -> None:
        config = parse_provider_config(TtsProvider.QWEN_CLOUD, {})
        assert isinstance(config, QwenCloudVoiceConfig)
        assert config.model == "qwen-audio-3.1-tts-flash"
        assert config.voice == "longanhuan_v3.1"
        assert config.language_type == "Chinese"
        assert config.uses_speech_synthesizer_endpoint is True
        assert config.optimize_instructions is True

    def test_tts_config_reuses_qwen_api_key_as_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("RNA_V2_TTS_QWEN_API_KEY", raising=False)
        monkeypatch.setenv("QWEN_API_KEY", "sk-shared-qwen")
        config = TtsConfig.from_env(env_file=None)
        assert config.qwen_api_key_value() == "sk-shared-qwen"

        monkeypatch.setenv("RNA_V2_TTS_QWEN_API_KEY", "sk-tts-dedicated")
        dedicated = TtsConfig.from_env(env_file=None)
        assert dedicated.qwen_api_key_value() == "sk-tts-dedicated"

    @pytest.mark.asyncio
    async def test_synthesizes_and_downloads_oss_audio_without_leaking_auth(self) -> None:
        post_paths: list[str] = []
        post_payloads: list[dict] = []
        oss_auth_headers: list[str | None] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith(
                ("/services/aigc/multimodal-generation/generation", "/services/audio/tts/SpeechSynthesizer")
            ):
                assert request.headers["authorization"] == "Bearer sk-test-key"
                post_paths.append(request.url.path)
                post_payloads.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(
                    200,
                    json={
                        "output": {
                            "audio": {
                                "url": "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/demo.wav",
                            }
                        }
                    },
                )
            if request.url.host == "dashscope-result-bj.oss-cn-beijing.aliyuncs.com":
                oss_auth_headers.append(request.headers.get("authorization"))
                return httpx.Response(200, content=b"RIFF-qwen-wav", headers={"content-type": "audio/wav"})
            return httpx.Response(404)

        config = QwenCloudVoiceConfig(
            default_instructions="用温柔亲切的语气说话",
            emotion_instructions={"shy": "用害羞、轻柔、声音略小的语气说话"},
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            synth = QwenCloudSynthesizer(
                "https://dashscope.aliyuncs.com/api/v1",
                api_key="sk-test-key",
                http_client=client,
            )
            assert synth.is_local is False
            assert await synth.health_check() is True

            audio = await synth.synthesize(
                SynthesisRequest(
                    speech_text="才、才不是专门在等你呢！",
                    provider=TtsProvider.QWEN_CLOUD,
                    provider_config=config,
                    emotion="SHY",
                )
            )
            assert audio.audio_bytes == b"RIFF-qwen-wav"
            assert audio.media_type == "audio/wav"
            assert audio.file_extension == "wav"

            # 非 instruct 模型不应发送 instructions 字段
            plain_config = QwenCloudVoiceConfig(
                model="qwen3-tts-flash",
                default_instructions="不应发送",
            )
            await synth.synthesize(
                SynthesisRequest(
                    speech_text="早安呀",
                    provider=TtsProvider.QWEN_CLOUD,
                    provider_config=plain_config,
                )
            )

        assert post_paths[0].endswith("/services/audio/tts/SpeechSynthesizer")
        assert post_paths[1].endswith("/services/aigc/multimodal-generation/generation")
        assert post_payloads[0] == {
            "model": "qwen-audio-3.1-tts-flash",
            "input": {
                "text": "才、才不是专门在等你呢！",
                "voice": "longanhuan_v3.1",
                "language_type": "Chinese",
                "instructions": "用害羞、轻柔、声音略小的语气说话",
                "optimize_instructions": True,
            },
        }
        assert "instructions" not in post_payloads[1]["input"]
        assert oss_auth_headers == [None, None]

    @pytest.mark.asyncio
    async def test_handles_missing_key_and_http_errors(self) -> None:
        state = {"status": 401}

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                state["status"],
                json={"code": "TestError", "message": f"status-{state['status']}"},
            )

        config = QwenCloudVoiceConfig()
        req = SynthesisRequest(
            speech_text="测试",
            provider=TtsProvider.QWEN_CLOUD,
            provider_config=config,
        )

        # 未配置密钥时 health_check 返回 False，调用合成报 ServiceUnavailable
        no_key = QwenCloudSynthesizer("https://dashscope.aliyuncs.com/api/v1", api_key=None)
        assert await no_key.health_check() is False
        with pytest.raises(ServiceUnavailable, match="API Key"):
            await no_key.synthesize(req)
        await no_key.aclose()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            synth = QwenCloudSynthesizer(
                "https://dashscope.aliyuncs.com/api/v1",
                api_key="sk-bad",
                http_client=client,
            )
            with pytest.raises(ServiceUnavailable, match="鉴权失败"):
                await synth.synthesize(req)

            state["status"] = 429
            with pytest.raises(TemporaryFailure, match="暂时不可用"):
                await synth.synthesize(req)

            state["status"] = 400
            with pytest.raises(InvalidInputError, match="TestError"):
                await synth.synthesize(req)
