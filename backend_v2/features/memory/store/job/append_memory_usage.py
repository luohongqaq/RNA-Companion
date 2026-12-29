"""在同一写事务中保存模型响应和用量，也可单独更新下一轮纠错反馈。

用量存在任务行 result_json 的 usage 数组里，不另建表。同一领取代次、同一
阶段、同一调用序号只记一次：执行器重放或重复上报时不会重复计量。
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ...domain.job import MemoryTaskKind
from ...domain.llm_progress import LlmSample
from ..orm_models import MemoryJobRow


class MemoryUsageAppending:
    """把一次调用的用量记到任务上。

    Args:
        session: 已开启的写事务会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入记录模型调用用量的写事务。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def run(
        self, job_id: str, attempt: int, usage: Mapping[str, Any] | None, now: datetime,
        sample: LlmSample | None = None,
    ) -> bool:
        """按领取代次更新单份采样，保留其他采样的最新结果。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。
            usage: 阶段、模型、调用序号及用量。仅保存反馈时为空。
            now: 记录时间。
            sample: 本次响应或纠错反馈对应的单份采样。

        Returns:
            写入或已经记过时为 True；不在这次领取名下时为 False。
        """

        row = await self._session.get(MemoryJobRow, job_id)
        if row is None or not row.is_running_attempt(attempt):
            return False

        result = MemoryTaskKind(row.job_type).result_for_update(row.result_json)
        if usage is not None:
            # 重复上报不追加用量，也不能用旧响应覆盖已经保存的反馈。
            if any(
                entry.get("attempt") == attempt
                and entry.get("stage") == usage.get("stage")
                and entry.get("call_seq") == usage.get("call_seq")
                for entry in result.usage
            ):
                return True
            result.usage.append({**dict(usage), "attempt": attempt})

        # 下一次网络调用前单独更新反馈，不占用调用序号。
        data = result.to_json()
        if sample is not None:
            data["llm_call_progress"] = sample.merge_into(result.llm_call)
        row.result_json = data
        row.updated_at = now
        await self._session.flush()
        return True
