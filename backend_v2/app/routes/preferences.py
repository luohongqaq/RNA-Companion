"""提供桌面设置页的快照、保存及模型连接测试接口。

仅导出可编辑参数和密钥存在标志。容器负责切换运行配置，模型测试只发送固定的探测文本。
"""

import asyncio
import time
from dataclasses import replace
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import SecretStr

from app.config import settings
from app.container import ApplicationContainer
from app.dependencies import get_container
from app.schemas.preferences import (
    ModelConnectionTestResponse, ProviderId, ProviderTestRequest,
    UserSettingsResponse, UserSettingsUpdateRequest, VectorSettingsUpdateRequest,
)
from contracts.settings import UserSettingsSnapshot
from infrastructure.llm import LlmClientFactory, LlmConnection
from infrastructure.llm.chat_client import model_statistics
from shared.errors import InvalidInputError, InvalidStateError, JobExecutionError
from shared.llm import LlmMessage, LlmRequest


def check_origin(request: Request, response: Response) -> None:
    """只允许配置的桌面/本地开发来源及无浏览器来源的本地客户端。"""
    response.headers["Cache-Control"] = "no-store"
    origin = request.headers.get("origin")
    if origin is not None and origin not in settings.allowed_cors_origins:
        raise InvalidInputError("请从本地设置页访问")


router = APIRouter(prefix="/api/v1/preferences", dependencies=[Depends(check_origin)])
Container = Annotated[ApplicationContainer, Depends(get_container)]


def _capabilities(container: ApplicationContainer) -> dict[str, str]:
    """按运行中的服务判断功能状态，配置存在不表示云端鉴权已通过。"""
    active = container.options
    memory = active.configs["memory"]
    runtime = container.memory_runtime
    indexed = runtime is not None and runtime.semantic_search is not None
    if not memory.enabled:
        status = "环境配置已关闭记忆生产"
    elif not active.settings.reply_api_key:
        status = "记忆生产暂停，请配置默认连接"
    elif not memory.review_api_key or not memory.review_api_key.get_secret_value().strip():
        status = "记忆生产暂停，请配置审核模型密钥"
    elif runtime is None:
        status = "记忆生产未启动"
    elif runtime.topic_enabled:
        status = "记忆生产已开启"
    else:
        status = "日记和画像可用，事件与主题需要向量索引配置"
    vector = "请配置 Qwen 密钥"
    if indexed:
        vector = "已启用"
    elif memory.embedding_api_key:
        vector = "已配置，等待记忆生产启用"
    recall = "已关闭"
    if active.recall_enabled:
        recall = "已启用" if container.recall_service else "未启动，请检查默认连接"
    return {
        "chat": "已启用" if container.reply_job_runner else "请分配聊天回复或默认连接",
        "compaction": "已启用" if container.handoff else "请分配默认连接或上下文压缩",
        "memory": status,
        "recall": recall,
        "vector": vector,
        "rerank": vector if memory.rerank_model.strip() else "已关闭",
        "tts": "已开启，需配置角色音色" if active.configs["tts"].enabled else "已关闭",
    }


@router.get("", response_model=UserSettingsResponse)
async def read_preferences(container: Container) -> dict:
    """读取已保存设置和当前后台生产状态。"""
    saved = container.settings_service.preferences()
    options = container.prepare_options(saved)
    memory = options.configs["memory"]
    capabilities = _capabilities(container)
    return {
        "version": saved.version,
        "providers": {
            key: {"name": item.name, "base_url": item.base_url, "configured": bool(item.api_key)}
            for key, item in saved.providers.items()
        },
        "defaults": options.defaults,
        "assignments": {
            role: {"provider_id": binding.provider_id, "model": binding.model}
            for role, binding in saved.assignments.items()
        },
        "values": saved.values,
        "models": options.model_names(),
        "restart_fields": ["memory.pool_size"] if memory.pool_size != container.memory_pool_size else [],
        "voice_key_configured": bool(options.configs["tts"].qwen_api_key),
        "voice_key_override": bool(saved.voice_key),
        "applying": bool(container.applying and not container.applying.done()),
        "error": container.apply_error, "memory_status": capabilities["memory"],
        "capabilities": capabilities,
        "chat_enabled": container.reply_job_runner is not None,
        "vector": {
            "base_url": memory.embedding_url, "configured": bool(memory.embedding_api_key),
            "overridden": saved.vector is not None, "embedding_model": memory.embedding_model,
            "dimension": memory.embedding_dimension, "rerank_model": memory.rerank_model,
        },
        "statistics": model_statistics(),
    }


@router.put("", response_model=UserSettingsResponse)
async def update_preferences(payload: UserSettingsUpdateRequest, container: Container) -> dict:
    """校验后原子保存，后台为后续任务应用配置。"""
    async with container.preferences_lock:
        if container.applying and not container.applying.done():
            raise InvalidStateError("上一份配置仍在应用，请稍后刷新")
        old = container.settings_service.preferences()
        if old.version != payload.version:
            raise InvalidStateError("配置已改变，请重新读取后再保存")
        providers = {
            identifier: provider.to_settings(old.providers.get(identifier))
            for identifier, provider in payload.providers.items()
        }
        assignments = {
            role: binding.to_binding()
            for role, binding in payload.assignments.items()
        }
        voice_key = old.voice_key
        if "voice_key" in payload.model_fields_set:
            if payload.voice_key is None:
                voice_key = None
            else:
                voice_key = payload.voice_key.get_secret_value().strip() or old.voice_key
        saved = UserSettingsSnapshot(
            payload.version, providers, assignments, payload.values, voice_key,
            vector=payload.resolve_vector(old.vector),
        )
        options = container.prepare_options(saved)
        saved_version = await container.settings_service.save_preferences(saved)
        container.applying = asyncio.create_task(
            container.apply_options(options, old, saved_version), name="settings.apply",
        )
        return await read_preferences(container)


@router.post("/vector/test/{kind}")
async def test_vector_connection(
    kind: Literal["embedding", "rerank"], payload: VectorSettingsUpdateRequest, container: Container,
) -> ModelConnectionTestResponse:
    """独立探测一个千问接口，草稿不落盘，响应不透传服务商的错误正文。"""
    saved = container.settings_service.preferences()
    if saved.version != payload.version:
        raise InvalidStateError("配置已改变，请重新读取后再测试")
    draft = replace(saved, vector=payload.resolve_vector(saved.vector))
    memory = container.prepare_options(draft).configs["memory"]
    if not memory.embedding_api_key:
        raise InvalidInputError("请填写 Qwen 密钥后测试")
    if kind == "rerank" and not memory.rerank_model.strip():
        raise InvalidInputError("当前配置已关闭重排")
    start = time.monotonic()
    try:
        await container.check_vector_connection(memory, rerank=kind == "rerank")
    except JobExecutionError as exc:
        if exc.error_type == "EmbeddingInvalidResponse":
            raise InvalidInputError(f"向量返回格式不符，请确认模型支持 {memory.embedding_dimension} 维") from None
        if exc.error_type == "RerankInvalidResponse":
            raise InvalidInputError("重排结果格式不符，请检查网关与模型") from None
        if exc.error_type in {"EmbeddingTimeout", "RerankTimeout"}:
            raise InvalidInputError("连接超时，请检查网络或稍后重试") from None
        raise InvalidInputError("测试失败，请检查地址、密钥和模型权限") from None
    except (ValueError, TimeoutError, OverflowError):
        raise InvalidInputError("测试失败，请检查地址、密钥和模型权限") from None
    return ModelConnectionTestResponse(seconds=round(time.monotonic() - start, 2))


@router.post("/test/{identifier}")
async def test_connection(
    identifier: ProviderId, payload: ProviderTestRequest, container: Container,
) -> ModelConnectionTestResponse:
    """通过实际模型客户端发送固定短句，不接触聊天历史或角色数据。"""
    old = container.settings_service.preferences().providers.get(identifier)
    provider = payload.to_settings(old)
    model_name = payload.model.strip()
    if not model_name:
        raise InvalidInputError("请填写测试模型 ID")
    if not provider.api_key:
        raise InvalidInputError("请填写密钥后测试")
    connection = LlmConnection(provider.base_url, SecretStr(provider.api_key))
    start = time.monotonic()
    try:
        request = LlmRequest(
            model=model_name, messages=(LlmMessage("user", "请只回复 OK"),),
            json_mode=False, timeout_seconds=container.options.configs["reply"].timeout_seconds,
        )
        async with LlmClientFactory({"probe": connection}) as clients:
            result = await clients.chat_client("probe").generate(request)
        if not result.content or not result.content.strip():
            raise InvalidInputError("模型未返回有效文本，请检查模型和接口类型")
    except (JobExecutionError, ValueError, TimeoutError):
        raise InvalidInputError("连接测试失败，请检查地址、密钥、模型和服务状态") from None
    return ModelConnectionTestResponse(seconds=round(time.monotonic() - start, 2))
