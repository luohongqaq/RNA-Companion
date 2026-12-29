"""从应用容器取出已经装配好的服务。

供路由声明依赖，未启用的可选服务统一返回不可用错误。
"""

from fastapi import Request

from features.character import CharacterService
from features.wizard import CharacterWizardService
from features.conversation import ConversationService, EventService, HandoffService, MessageService
from features.settings import SettingsService
from features.memory import MemoryProductionService, MemoryQueryService
from features.tts import SpeechService, VoiceProfileService
from shared.errors import ServiceUnavailable

from .container import ApplicationContainer


def get_container(request: Request) -> ApplicationContainer:
    """返回当前请求所属应用的容器。

    Args:
        request: 当前请求，用于访问应用状态。

    Returns:
        启动时装配好的容器。
    """

    return request.app.state.container


def get_settings_service(request: Request) -> SettingsService:
    """返回应用启动时装配的模型设置服务。

    Args:
        request: 当前请求，用于访问应用状态。

    Returns:
        已记录启动快照的设置服务。
    """

    return get_container(request).settings_service


def get_character_service(request: Request) -> CharacterService:
    """返回应用启动时装配的角色服务。

    Args:
        request: 当前请求，用于访问应用状态。

    Returns:
        已装配存储实现的角色服务。
    """

    return get_container(request).character_service


def get_character_wizard(request: Request) -> CharacterWizardService:
    """返回应用启动时装配的角色向导。

    Args:
        request: 当前请求，用于访问应用状态。

    Returns:
        已装配的向导。
    """

    return get_container(request).character_wizard


def get_conversation_service(request: Request) -> ConversationService:
    """返回应用启动时装配的对话服务。

    Args:
        request: 当前请求，用于访问应用状态。

    Returns:
        已装配存储实现的对话服务。
    """

    return get_container(request).conversation_service


def get_memory_production_service(request: Request) -> MemoryProductionService:
    """取得已启动的记忆服务，未启用时由公共错误处理器返回 503。"""
    service = get_container(request).memory_production_service
    if service is None:
        raise ServiceUnavailable("记忆生产未启用")
    return service


def get_memory_query_service(request: Request) -> MemoryQueryService:
    """返回正式记忆只读查询服务，记忆生产关闭时仍可浏览历史记录。

    Args:
        request: 当前请求，用于访问应用状态。

    Returns:
        已绑定业务库的只读记忆查询服务。
    """
    return get_container(request).memory_query_service


def get_message_service(request: Request) -> MessageService:
    """返回处理消息读写、取消和重试的服务。"""
    return get_container(request).message_service


def reply_dispatcher_enabled(request: Request) -> bool:
    """报告本次启动是否装配了回复派发器，避免排队被误认为生成中。"""
    return get_container(request).reply_job_runner is not None


def get_event_service(request: Request) -> EventService:
    """返回补读与订阅共用的事件服务。"""
    return get_container(request).event_service


def get_handoff_service(request: Request) -> HandoffService:
    """返回应用启动时装配的交接服务。

    Args:
        request: 当前请求，用于访问应用状态。

    Returns:
        负责窗口交接和封存的服务。

    Raises:
        ServiceUnavailable: 没有配置模型密钥，摘要和封存没有装配。
    """

    handoff = getattr(get_container(request), "handoff", None)
    if handoff is None:
        raise ServiceUnavailable("摘要没有启用，封存不可用。")
    return handoff


def get_voice_profile_service(request: Request) -> VoiceProfileService:
    """返回应用启动时装配的角色音色档案服务。"""
    return get_container(request).tts_voice_profile_service


def get_speech_service(request: Request) -> SpeechService:
    """返回应用启动时装配的语音合成服务。"""
    return get_container(request).tts_speech_service
