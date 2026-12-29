"""按缓存键读取音频缓存索引记录。

由 `SQLiteTtsStore.get_audio_cache()` 在读会话中调用，命中后再交由服务层按
`relative_path` 从音频存储读取真实字节。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.audio_cache import AudioCacheRecord
from .orm_models import AudioCacheRow


class AudioCacheReading:
    """按缓存键查询音频缓存索引。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话。"""
        self._session = session

    async def run(self, cache_key: str) -> AudioCacheRecord | None:
        """查询单条音频缓存索引记录。

        Args:
            cache_key: 确定性缓存键。

        Returns:
            音频缓存索引；未命中时返回 None。
        """
        row = await self._session.scalar(
            select(AudioCacheRow).where(AudioCacheRow.cache_key == cache_key)
        )
        return row.to_domain() if row is not None else None
