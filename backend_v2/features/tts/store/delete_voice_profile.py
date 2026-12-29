"""删除单个角色的音色档案。

由 `SQLiteTtsStore.delete_voice_profile()` 在写事务中调用，只删除档案记录，
历史音频缓存文件的清理按需由服务层另行安排。
"""

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from .orm_models import VoiceProfileRow


class VoiceProfileDeleting:
    """删除单个角色的音色档案。

    Args:
        session: 已开启的数据库写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话。"""
        self._session = session

    async def run(self, character_id: str) -> bool:
        """删除指定角色的音色档案。

        Args:
            character_id: 角色标识。

        Returns:
            是否实际删除了已有记录。
        """
        result = await self._session.execute(
            delete(VoiceProfileRow).where(VoiceProfileRow.character_id == character_id)
        )
        return (result.rowcount or 0) > 0
