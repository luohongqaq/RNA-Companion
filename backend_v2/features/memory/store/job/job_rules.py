"""定义记忆任务扫描、领取和阶段提交时的公共规则。

公共流程处理到期时间、租约和代次。各类型按需补充扫描条件、领取前检查
和阶段写入，所有操作复用仓储提供的会话。
"""

from datetime import datetime

from sqlalchemy import true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ...domain.job_progress import MemoryJobProgress
from ..orm_models import MemoryJobRow


class MemoryJobRules:
    """默认允许领取、沿用进度并直接推进阶段。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次仓储操作的数据库会话。

        Args:
            session: 由仓储管理事务边界的会话。
        """
        self._session = session

    @staticmethod
    def claim_condition(now: datetime) -> ColumnElement[bool]:
        """构造扫描与写入租约共用的条件。

        Args:
            now: 本次判断使用的时间，供有顺序限制的任务使用。

        Returns:
            默认允许任意顺序的 SQL 条件。
        """
        return true()

    async def can_claim(self, row: MemoryJobRow, now: datetime) -> bool:
        """在加载进度前判断能否尝试写入租约。

        Args:
            row: 待领取任务。
            now: 本次领取时间。

        Returns:
            默认返回 True，最终由条件更新决定是否领取成功。
        """
        return True

    async def prepare_progress(
        self, row: MemoryJobRow, progress: MemoryJobProgress,
    ) -> MemoryJobProgress:
        """准备本次领取要使用的任务进度。

        Args:
            row: 已领取的任务行。
            progress: 从任务结果恢复的业务进度。

        Returns:
            默认沿用已恢复的进度。
        """
        return progress

    async def commit_stage(
        self, row: MemoryJobRow, progress: MemoryJobProgress, now: datetime,
    ) -> bool:
        """在推进阶段前完成任务特有的校验和写入。

        Args:
            row: 已核对领取代次的运行中任务。
            progress: 当前阶段产出的进度。
            now: 本次提交时间。

        Returns:
            可以继续推进时返回 True。返回 False 表示来源已变化，任务已重新待领。
        """
        return True
