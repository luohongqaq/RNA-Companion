"""在写事务内重新检查并重开封存窗口中仍需人工处理的失败任务。

复用 `WindowStatusReading.inspect()` 判定覆盖和接管情况，提交后再由服务通知派发器。
"""

from sqlalchemy.ext.asyncio import AsyncSession

from shared.jobs import JobCandidate
from shared.time import BackendTime

from ...domain.job import MemoryTaskKind
from .read_window_status import WindowStatusReading
from .reopen_memory_job import MemoryJobReopening


class WindowJobRetrying:
    """在写事务内筛选并重开封存窗口的失败记忆任务。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定仓储提供的写事务会话。"""
        self._session = session

    async def run(
        self, window_id: str, kinds: frozenset[MemoryTaskKind],
    ) -> list[JobCandidate]:
        """重新核对本窗失败任务并将其转为待领取状态。

        Args:
            window_id: 已校验归属的封存窗口。
            kinds: 当前启用的记忆生产链。

        Returns:
            通过重开校验并已转为待领取的任务列表。
        """
        _, candidates = await WindowStatusReading(self._session).inspect(window_id, kinds)
        reopening = MemoryJobReopening(self._session)
        now = BackendTime.now()
        reopened = []
        for candidate in candidates:
            if await reopening.run(candidate.job_id, "窗口人工重试", now):
                reopened.append(candidate)
        return reopened
