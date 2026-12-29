"""管理角色音色档案的读取、保存与删除。

由 HTTP 路由层调用，负责校验角色存在、持久化角色音色参数，并在删除音色档案时
顺手清理该角色的历史音频缓存索引与本地缓存文件。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from contracts.tts import CharacterVoiceProfile, SaveVoiceProfileCommand

from .audio_storage import AudioStorage
from .tts_store import TtsStore

logger = logging.getLogger("rna_companion.tts")

CharacterExistenceChecker = Callable[[str], Awaitable[None]]


class VoiceProfileService:
    """角色音色档案业务服务。

    Args:
        store: 语音合成模块持久化仓储。
        audio_storage: 音频文件存储，用于删除音色时同步清理磁盘缓存。
        ensure_character_exists: 可选的角色存在性校验回调（由容器从角色模块注入）。
    """

    def __init__(
        self,
        store: TtsStore,
        audio_storage: AudioStorage,
        *,
        ensure_character_exists: CharacterExistenceChecker | None = None,
    ) -> None:
        """注入音色仓储、音频存储与可选角色存在性校验回调。"""
        self._store = store
        self._audio_storage = audio_storage
        self._ensure_character_exists = ensure_character_exists

    async def get_voice_profile(self, character_id: str) -> CharacterVoiceProfile | None:
        """查询单个角色的音色档案。

        Args:
            character_id: 角色标识。

        Returns:
            角色音色档案；尚未配置时返回 None。
        """
        return await self._store.get_voice_profile(character_id)

    async def get_speech_language(self, character_id: str) -> str | None:
        """查询角色当前已启用音色的朗读语种，供回复模块决定是否切换双语提示词。

        Args:
            character_id: 角色标识。

        Returns:
            归一化后的语种代码（如 `"ja"` 或 `"zh"`）；未配置或已关闭语音时返回 None。
        """
        profile = await self._store.get_voice_profile(character_id)
        if profile is None or not profile.enabled:
            return None
        return profile.speech_language

    async def save_voice_profile(
        self,
        character_id: str,
        command: SaveVoiceProfileCommand,
    ) -> CharacterVoiceProfile:
        """校验角色存在后保存或更新音色档案。

        修改发声参数会生成新的 `config_fingerprint`，旧缓存键将自然失效，
        下次点播时自动触发重新合成。

        Args:
            character_id: 角色标识。
            command: 已校验的音色保存命令。

        Returns:
            落库后的角色音色档案。
        """
        if self._ensure_character_exists is not None:
            await self._ensure_character_exists(character_id)
        return await self._store.save_voice_profile(character_id, command)

    async def delete_voice_profile(self, character_id: str) -> bool:
        """删除单个角色的音色档案，并清理其历史音频缓存。

        Args:
            character_id: 角色标识。

        Returns:
            是否实际删除了已存在的音色档案。
        """
        deleted = await self._store.delete_voice_profile(character_id)
        relative_paths = await self._store.delete_character_audio_caches(character_id)
        for relative_path in relative_paths:
            try:
                await self._audio_storage.delete_audio(relative_path)
            except Exception:
                # 磁盘单个缓存文件清理失败只记日志，不阻断音色删除主流程。
                logger.warning(
                    "tts.delete_cache_file_failed character_id=%s path=%s",
                    character_id,
                    relative_path,
                    exc_info=True,
                )
        return deleted
