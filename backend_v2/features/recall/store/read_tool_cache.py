"""按固定快照版本读取跨回合复用的底层工具命中缓存。

由 `SQLiteRecallStore.read_tool_cache()` 调用，按
`(character_id, snapshot_version, tool_name, args_hash)` 精确查找 `recall_tool_cache`。
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..branches.memory.domain.search import RecallToolCacheRecord
from .orm_models import RecallToolCacheRow


class RecallToolCacheReading:
    """按角色、快照版本、工具名与规范化参数哈希读取跨回合工具缓存。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定本次只读查询使用的异步会话。

        Args:
            session: 由仓储管理的只读异步会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        snapshot_version: int,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> RecallToolCacheRecord | None:
        """查询同一快照版本下相同工具与参数的缓存结果。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 当前召回固定的目录快照版本号。
            tool_name: 工具名称。
            arguments: 工具调用参数字典。

        Returns:
            命中时返回 `RecallToolCacheRecord`，未命中时返回 None。
        """
        args_hash = RecallToolCacheRecord.compute_args_hash(arguments)
        row = (await self._session.execute(
            select(RecallToolCacheRow).where(
                RecallToolCacheRow.character_id == character_id,
                RecallToolCacheRow.snapshot_version == snapshot_version,
                RecallToolCacheRow.tool_name == tool_name,
                RecallToolCacheRow.args_hash == args_hash,
            )
        )).scalar_one_or_none()
        if row is None:
            return None
        return row.to_domain()
