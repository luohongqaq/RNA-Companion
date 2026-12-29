"""保存或覆盖一条音频缓存索引记录。

由 `SQLiteTtsStore.save_audio_cache()` 在写事务中调用。音频文件先落盘再写入
索引，采用同键幂等覆盖，防止极端并发下的主键冲突。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.audio_cache import AudioCacheRecord
from .orm_models import AudioCacheRow


class AudioCacheSaving:
    """写入或覆盖单条音频缓存索引。

    Args:
        session: 已开启的数据库写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话。"""
        self._session = session

    async def run(self, record: AudioCacheRecord) -> AudioCacheRecord:
        """保存音频缓存索引记录。

        Args:
            record: 已校验的音频缓存领域对象。

        Returns:
            已落库的缓存记录。
        """
        row = await self._session.scalar(
            select(AudioCacheRow).where(AudioCacheRow.cache_key == record.cache_key)
        )
        if row is None:
            self._session.add(AudioCacheRow.from_domain(record))
        else:
            row.apply_domain(record)

        await self._session.flush()
        return record
