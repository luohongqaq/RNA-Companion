"""刷新音频缓存记录的最近访问时间。

由 `SQLiteTtsStore.touch_audio_cache()` 在写事务中调用，用于在缓存命中后记录
最新播放时间，供后续容量治理与旧文件清理使用。
"""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from .orm_models import AudioCacheRow


class AudioCacheTouching:
    """更新单条音频缓存的最近访问时间。

    Args:
        session: 已开启的数据库写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话。"""
        self._session = session

    async def run(self, cache_key: str, accessed_at: datetime) -> bool:
        """将指定缓存键的 `last_accessed_at` 更新为给定时间。

        Args:
            cache_key: 确定性缓存键。
            accessed_at: 本次访问的 UTC 时间。

        Returns:
            是否存在并更新了对应记录。
        """
        result = await self._session.execute(
            update(AudioCacheRow)
            .where(AudioCacheRow.cache_key == cache_key)
            .values(last_accessed_at=accessed_at)
        )
        return (result.rowcount or 0) > 0
