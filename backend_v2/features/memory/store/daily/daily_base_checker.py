"""在保存日记候选的写事务内复核正式底稿。

阶段提交脚本传入已有会话和生成进度。只查角色在归属日的当前版本引用，
首次生成要求仍无正式日记。发生变化时由公共提交脚本负责重新排队。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...domain.daily.progress import DailyJobProgress, DailyRevisionRef
from ..orm_models import MemoryDailyRow


class DailyBaseChecker:
    """在阶段提交的同一写事务里检查日记底稿。"""

    def __init__(self, session: AsyncSession) -> None:
        """在任务事务中复核底稿，避免核对与写入分离。

        Args:
            session: 领取或提交日记任务时使用的会话。
        """
        self._session = session

    async def matches(
        self, character_id: str, progress: DailyJobProgress,
    ) -> bool:
        """比较生成时和提交时的正式日记版本。

        Args:
            character_id: 登记任务的角色标识。
            progress: 包含归属日和底稿引用的生成进度。

        Returns:
            文档标识、版本、指纹都一致，或两次均无底稿时返回 True。
        """
        daily = MemoryDailyRow
        # 复用提交事务，只读当前版本引用，无需再次加载和解析日记正文。
        result = await self._session.execute(
            select(daily.document_id, daily.current_revision, daily.content_hash).where(
                daily.character_id == character_id,
                daily.memory_date == progress.memory_date,
            )
        )
        current = result.one_or_none()
        # 首次生成时两边都应为空，期间新增的正式日记也会使候选过期。
        ref = DailyRevisionRef(*current) if current is not None else None
        return ref == progress.base_daily_ref
