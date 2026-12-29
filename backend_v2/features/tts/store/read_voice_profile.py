"""按角色标识读取音色档案。

由 `SQLiteTtsStore.get_voice_profile()` 在读会话中调用，将数据库行还原为
公开契约 `CharacterVoiceProfile`。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.tts import CharacterVoiceProfile

from .orm_models import VoiceProfileRow


class VoiceProfileReading:
    """按角色标识查询音色档案。

    Args:
        session: 已开启的数据库会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话。"""
        self._session = session

    async def run(self, character_id: str) -> CharacterVoiceProfile | None:
        """查询单个角色的音色档案。

        Args:
            character_id: 角色标识。

        Returns:
            角色音色档案；尚未配置时返回 None。
        """
        row = await self._session.scalar(
            select(VoiceProfileRow).where(VoiceProfileRow.character_id == character_id)
        )
        return row.to_domain() if row is not None else None
