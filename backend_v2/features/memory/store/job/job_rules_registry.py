"""为扫描、领取和阶段提交装配同一套记忆任务规则。

规则实例绑定当前会话，随本次数据库操作结束释放。
"""

from sqlalchemy.ext.asyncio import AsyncSession

from ...domain.job import MemoryTaskKind
from ..daily.job_rules import DailyJobRules
from ..event.job_rules import EventJobRules
from ..profile.job_rules import UserProfileJobRules
from ..topic.job_rules import TopicJobRules
from .job_rules import MemoryJobRules


def build_job_rules(session: AsyncSession) -> dict[MemoryTaskKind, MemoryJobRules]:
    """按任务类型绑定本次仓储操作使用的规则。

    Args:
        session: 当前仓储操作的数据库会话。

    Returns:
        任务类型到领取和提交规则的映射。
    """
    return {
        MemoryTaskKind.CREATE_DAILY: DailyJobRules(session),
        MemoryTaskKind.EXTRACT_EVENTS: EventJobRules(session),
        MemoryTaskKind.CONSOLIDATE_TOPIC: TopicJobRules(session),
        MemoryTaskKind.EXTRACT_PROFILE: UserProfileJobRules(session),
    }
