"""语音合成（TTS）与角色音色档案的 HTTP 路由。

提供引擎状态查询、角色音色档案 CRUD、设置页试听以及按 `message_id` 获取
消息语音流的统一接口。路由只负责入参转换与 HTTP 响应封装，音频缓存、单飞去重
与引擎调度全部交由 `SpeechService` 与 `VoiceProfileService` 完成。
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response
from fastapi.responses import StreamingResponse

from app.dependencies import get_speech_service, get_voice_profile_service
from app.schemas.tts import (
    TtsPreviewRequest,
    TtsProviderResponse,
    TtsProvidersResponse,
    VoiceProfileResponse,
    VoiceProfileUpsertRequest,
)
from contracts.tts import SpeechAudioResult
from features.tts import SpeechService, VoiceProfileService
from shared.errors import NotFoundError

router = APIRouter(prefix="/api/v1", tags=["语音合成"])
VoiceServiceDep = Annotated[VoiceProfileService, Depends(get_voice_profile_service)]
SpeechServiceDep = Annotated[SpeechService, Depends(get_speech_service)]


def _build_audio_response(result: SpeechAudioResult, *, cache_control: str) -> Response:
    """将语音合成结果转换为音频二进制响应或 204 正常跳过响应。"""
    if not result.has_audio:
        headers = {}
        if result.skip_reason is not None:
            headers["X-TTS-Skip-Reason"] = result.skip_reason.value
        return Response(status_code=204, headers=headers)

    headers = {
        "Cache-Control": cache_control,
        "X-TTS-Cache-Hit": "true" if result.cache_hit else "false",
    }
    if result.provider is not None:
        headers["X-TTS-Provider"] = result.provider.value
    return Response(
        content=result.audio_bytes,
        media_type=result.media_type,
        headers=headers,
    )


async def _stream_audio(
    synthesize: Callable[[Callable[[int, bytes], None]], Coroutine[Any, Any, SpeechAudioResult]],
) -> Response:
    """等到有真实采样才发送流式响应，保留缓存、跳过和首片前失败的 HTTP 语义。"""
    chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
    sample_rate = 0

    def enqueue(rate: int, chunk: bytes) -> None:
        """在合成协程中接收片段，网络发送由响应迭代器负责。"""
        nonlocal sample_rate
        sample_rate = rate
        chunks.put_nowait(chunk)

    task = asyncio.create_task(synthesize(enqueue))
    task.add_done_callback(lambda _: chunks.put_nowait(None))
    try:
        first = await chunks.get()
    except asyncio.CancelledError:
        task.cancel()
        raise
    if first is None:
        return _build_audio_response(await task, cache_control="no-store")

    async def body(initial: bytes) -> AsyncIterator[bytes]:
        """合成中途失败时中断传输，避免客户端把半段语音当成正常结束。"""
        try:
            yield initial
            while (chunk := await chunks.get()) is not None:
                yield chunk
            await task
        finally:
            task.cancel()

    return StreamingResponse(
        body(first),
        media_type=f"audio/x-pcm;rate={sample_rate}",
        headers={"Cache-Control": "no-store", "X-TTS-Cache-Hit": "false"},
    )


@router.get("/tts/providers", response_model=TtsProvidersResponse)
async def list_tts_providers(service: SpeechServiceDep) -> TtsProvidersResponse:
    """列出所有已注册的语音合成引擎及其实时可用状态。"""
    infos = await service.list_providers()
    return TtsProvidersResponse(items=[TtsProviderResponse.from_info(info) for info in infos])


@router.get("/characters/{character_id}/voice", response_model=VoiceProfileResponse)
async def get_character_voice(
    character_id: str,
    service: VoiceServiceDep,
) -> VoiceProfileResponse:
    """读取指定角色的音色档案；未配置时返回 404。"""
    profile = await service.get_voice_profile(character_id)
    if profile is None:
        raise NotFoundError(f"角色 {character_id} 尚未配置音色档案。")
    return VoiceProfileResponse.from_profile(profile)


@router.put("/characters/{character_id}/voice", response_model=VoiceProfileResponse)
async def save_character_voice(
    character_id: str,
    payload: VoiceProfileUpsertRequest,
    service: VoiceServiceDep,
) -> VoiceProfileResponse:
    """保存或更新指定角色的音色档案。"""
    profile = await service.save_voice_profile(character_id, payload.to_command())
    return VoiceProfileResponse.from_profile(profile)


@router.delete("/characters/{character_id}/voice", status_code=204)
async def delete_character_voice(
    character_id: str,
    service: VoiceServiceDep,
) -> Response:
    """删除指定角色的音色档案并清理其历史音频缓存。"""
    await service.delete_voice_profile(character_id)
    return Response(status_code=204)


@router.get("/tts/messages/{message_id}/audio")
async def get_message_audio(
    message_id: str,
    service: SpeechServiceDep,
    stream: bool = False,
) -> Response:
    """获取单条角色回复的语音音频（新回复播放与历史重播共用本接口）。"""
    if stream:
        return await _stream_audio(lambda listener: service.synthesize_message(message_id, on_pcm=listener))
    result = await service.synthesize_message(message_id)
    return _build_audio_response(result, cache_control="private, max-age=3600")


@router.post("/tts/preview")
async def preview_character_voice(
    payload: TtsPreviewRequest,
    service: SpeechServiceDep,
    stream: bool = False,
) -> Response:
    """使用角色当前音色配置即时试听文本，不写入音频缓存。"""
    async def preview(listener: Callable[[int, bytes], None] | None) -> SpeechAudioResult:
        """按本次试听参数合成，可选接收实时片段。"""
        return await service.preview(
            payload.character_id, payload.text, emotion=payload.emotion,
            speed=payload.speed, on_pcm=listener,
        )

    if stream:
        return await _stream_audio(preview)
    return _build_audio_response(await preview(None), cache_control="no-store")
