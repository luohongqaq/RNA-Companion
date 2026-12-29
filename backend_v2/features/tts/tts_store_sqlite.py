"""为语音合成（TTS）模块的角色音色档案与音频缓存索引开启 SQLite 会话和事务。

由 `features/tts/runtime.py` 装配并注入 `VoiceProfileService` 与 `SpeechService`。
本文件只管理数据库会话和事务边界，具体 SQL 读写由 `store/` 下的事务脚本完成。
"""

from contracts.tts import CharacterVoiceProfile, SaveVoiceProfileCommand
from infrastructure.sqlite import SQLiteDatabase
from shared.time import BackendTime

from .domain.audio_cache import AudioCacheRecord
from .store.delete_audio_cache import AudioCacheDeleting
from .store.delete_voice_profile import VoiceProfileDeleting
from .store.read_audio_cache import AudioCacheReading
from .store.read_voice_profile import VoiceProfileReading
from .store.save_audio_cache import AudioCacheSaving
from .store.save_voice_profile import VoiceProfileSaving
from .store.touch_audio_cache import AudioCacheTouching
from .tts_store import TtsStore


class SQLiteTtsStore(TtsStore):
    """基于 SQLite 的语音合成仓储实现。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        """绑定应用启动时打开的 SQLite 数据库。

        Args:
            database: 共享业务数据库实例。
        """
        self._database = database

    async def get_voice_profile(self, character_id: str) -> CharacterVoiceProfile | None:
        """读取指定角色的音色档案。

        Args:
            character_id: 角色标识。

        Returns:
            角色音色档案；未配置时返回 None。
        """
        async with self._database.db_session() as session:
            return await VoiceProfileReading(session).run(character_id)

    async def save_voice_profile(
        self,
        character_id: str,
        command: SaveVoiceProfileCommand,
    ) -> CharacterVoiceProfile:
        """新增或覆盖保存单个角色的音色档案。

        Args:
            character_id: 角色标识。
            command: 已校验的保存命令。

        Returns:
            保存后的角色音色档案。
        """
        async with self._database.transaction() as session:
            return await VoiceProfileSaving(session).run(
                character_id, command, BackendTime.now(),
            )

    async def delete_voice_profile(self, character_id: str) -> bool:
        """删除单个角色的音色档案。

        Args:
            character_id: 角色标识。

        Returns:
            是否实际删除了已有记录。
        """
        async with self._database.transaction() as session:
            return await VoiceProfileDeleting(session).run(character_id)

    async def get_audio_cache(self, cache_key: str) -> AudioCacheRecord | None:
        """按缓存键读取音频缓存索引。

        Args:
            cache_key: 确定性缓存键。

        Returns:
            音频缓存索引；未命中时返回 None。
        """
        async with self._database.db_session() as session:
            return await AudioCacheReading(session).run(cache_key)

    async def save_audio_cache(self, record: AudioCacheRecord) -> AudioCacheRecord:
        """保存或覆盖单条音频缓存索引记录。

        Args:
            record: 已校验的音频缓存记录。

        Returns:
            已落库的音频缓存记录。
        """
        async with self._database.transaction() as session:
            return await AudioCacheSaving(session).run(record)

    async def touch_audio_cache(self, cache_key: str) -> bool:
        """刷新指定缓存键的最近访问时间。

        Args:
            cache_key: 确定性缓存键。

        Returns:
            是否命中并更新了记录。
        """
        async with self._database.transaction() as session:
            return await AudioCacheTouching(session).run(cache_key, BackendTime.now())

    async def delete_audio_cache(self, cache_key: str) -> bool:
        """删除单条音频缓存索引。

        Args:
            cache_key: 确定性缓存键。

        Returns:
            是否实际删除了已有记录。
        """
        async with self._database.transaction() as session:
            return await AudioCacheDeleting(session).run(cache_key)

    async def delete_character_audio_caches(self, character_id: str) -> list[str]:
        """删除指定角色的全部音频缓存索引并返回待清理的磁盘相对路径列表。

        Args:
            character_id: 角色标识。

        Returns:
            被删记录对应的相对路径列表。
        """
        async with self._database.transaction() as session:
            return await AudioCacheDeleting(session).delete_by_character(character_id)
