"""保存或更新单个角色的音色档案。

由 `SQLiteTtsStore.save_voice_profile()` 在写事务中调用。首次配置时写入创建
与更新时间；再次保存时保留原 `created_at` 并更新参数与配置指纹。
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.tts import CharacterVoiceProfile, SaveVoiceProfileCommand

from .orm_models import VoiceProfileRow


class VoiceProfileSaving:
    """保存或更新单个角色的音色档案。

    Args:
        session: 已开启的数据库写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """复用仓储传入的数据库会话。"""
        self._session = session

    async def run(
        self,
        character_id: str,
        command: SaveVoiceProfileCommand,
        now: datetime,
    ) -> CharacterVoiceProfile:
        """新增或覆盖保存角色音色档案。

        Args:
            character_id: 角色标识。
            command: 已校验的保存命令。
            now: 当前 UTC 时间。

        Returns:
            落库后的角色音色档案视图。
        """
        row = await self._session.scalar(
            select(VoiceProfileRow).where(VoiceProfileRow.character_id == character_id)
        )
        if row is None:
            row = VoiceProfileRow.from_command(character_id, command, now)
            self._session.add(row)
        else:
            row.apply_command(command, now)

        await self._session.flush()
        return row.to_domain()
