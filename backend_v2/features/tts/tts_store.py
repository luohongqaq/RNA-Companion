"""声明语音合成（TTS）模块的持久化仓储端口。

`VoiceProfileService` 与 `SpeechService` 仅依赖本抽象基类读写角色音色档案和
音频缓存索引，不直接感知 SQLite 或 ORM 行对象。具体实现由 `tts_store_sqlite.py`
提供，测试可替换为内存替身。
"""

from abc import ABC, abstractmethod

from contracts.tts import CharacterVoiceProfile, SaveVoiceProfileCommand

from .domain.audio_cache import AudioCacheRecord


class TtsStore(ABC):
    """语音合成模块持久化端口。"""

    @abstractmethod
    async def get_voice_profile(self, character_id: str) -> CharacterVoiceProfile | None:
        """读取指定角色的音色档案；未配置时返回 None。"""

    @abstractmethod
    async def save_voice_profile(
        self,
        character_id: str,
        command: SaveVoiceProfileCommand,
    ) -> CharacterVoiceProfile:
        """新增或覆盖保存单个角色的音色档案。"""

    @abstractmethod
    async def delete_voice_profile(self, character_id: str) -> bool:
        """删除单个角色的音色档案；返回是否实际删除了记录。"""

    @abstractmethod
    async def get_audio_cache(self, cache_key: str) -> AudioCacheRecord | None:
        """按缓存键查询音频缓存索引；未命中时返回 None。"""

    @abstractmethod
    async def save_audio_cache(self, record: AudioCacheRecord) -> AudioCacheRecord:
        """保存或覆盖单条音频缓存索引记录。"""

    @abstractmethod
    async def touch_audio_cache(self, cache_key: str) -> bool:
        """刷新指定缓存键的最近访问时间；返回是否命中记录。"""

    @abstractmethod
    async def delete_audio_cache(self, cache_key: str) -> bool:
        """删除单条音频缓存索引；返回是否实际删除了记录。"""

    @abstractmethod
    async def delete_character_audio_caches(self, character_id: str) -> list[str]:
        """删除指定角色的全部音频缓存索引，并返回待清理的磁盘相对路径列表。"""
