"""写入或更新同一快照版本下跨回合复用的底层工具命中缓存。

由 `SQLiteRecallStore.save_tool_cache()` 调用，仅保存不依赖单回合临时编号的
底层业务载荷，重复键时覆盖更新。
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.time import BackendTime

from ..branches.memory.domain.search import RecallToolCacheRecord
from .orm_models import RecallToolCacheRow


class RecallToolCacheSaving:
    """写入或更新同一快照版本下指定工具与参数的跨回合缓存。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次写事务使用的异步会话。

        Args:
            session: 由仓储管理的异步写会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        snapshot_version: int,
        tool_name: str,
        arguments: Mapping[str, Any],
        payload: Mapping[str, Any],
        *,
        now: datetime,
    ) -> RecallToolCacheRecord:
        """保存不依赖临时编号的底层工具结果，重复键时覆盖为最新载荷。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            tool_name: 工具名称。
            arguments: 工具调用参数字典。
            payload: 序列化友好的底层工具业务结果。
            now: 当前 UTC 时间。

        Returns:
            已落库的 `RecallToolCacheRecord`。
        """
        args_dict = dict(arguments)
        payload_dict = dict(payload)
        args_hash = RecallToolCacheRecord.compute_args_hash(args_dict)
        utc_now = BackendTime.utc(now)

        existing = (await self._session.execute(
            select(RecallToolCacheRow).where(
                RecallToolCacheRow.character_id == character_id,
                RecallToolCacheRow.snapshot_version == snapshot_version,
                RecallToolCacheRow.tool_name == tool_name,
                RecallToolCacheRow.args_hash == args_hash,
            )
        )).scalar_one_or_none()

        if existing is None:
            existing = RecallToolCacheRow(
                character_id=character_id,
                snapshot_version=snapshot_version,
                tool_name=tool_name,
                args_hash=args_hash,
                args_json=args_dict,
                payload_json=payload_dict,
                created_at=utc_now,
            )
            self._session.add(existing)
        else:
            existing.args_json = args_dict
            existing.payload_json = payload_dict
            existing.created_at = utc_now

        await self._session.flush()
        return existing.to_domain()
