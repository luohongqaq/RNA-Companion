"""删除单条或按角色批量删除音频缓存索引记录。

由 `SQLiteTtsStore` 在写事务中调用：单条删除用于清理丢失或损坏磁盘文件对应的
悬空索引；按角色删除会返回被删记录的相对路径列表，供上层同步清理磁盘文件。
"""

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .orm_models import AudioCacheRow


class AudioCacheDeleting:
    """删除音频缓存索引记录。

    Args:
        session: 已开启的数据库写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话。"""
        self._session = session

    async def run(self, cache_key: str) -> bool:
        """按缓存键删除单条音频缓存索引。

        Args:
            cache_key: 确定性缓存键。

        Returns:
            是否实际删除了已有记录。
        """
        result = await self._session.execute(
            delete(AudioCacheRow).where(AudioCacheRow.cache_key == cache_key)
        )
        return (result.rowcount or 0) > 0

    async def delete_by_character(self, character_id: str) -> list[str]:
        """删除指定角色的全部音频缓存索引，并返回其落盘相对路径列表。

        Args:
            character_id: 角色标识。

        Returns:
            已删除索引对应的相对路径列表，供服务层继续删除本地文件。
        """
        relative_paths = list(
            (
                await self._session.scalars(
                    select(AudioCacheRow.relative_path).where(
                        AudioCacheRow.character_id == character_id
                    )
                )
            ).all()
        )
        if not relative_paths:
            return []
        await self._session.execute(
            delete(AudioCacheRow).where(AudioCacheRow.character_id == character_id)
        )
        return relative_paths
