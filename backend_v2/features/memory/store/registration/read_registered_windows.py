"""批量查一页窗口里哪些已经在某条链登记过。

扫描器拿到一页窗口事实后先问这里，把已登记的整批排除，不逐窗回表。
"""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...domain.registration import MemoryChain
from ..orm_models import MemoryRegistrationRow


class RegisteredWindowReading:
    """按链批量查登记记录。

    Args:
        session: 已开启的只读会话。
    """

    def __init__(self, session: AsyncSession) -> None:
        """接入查询窗口登记记录的只读会话。

        Args:
            session: 仓储提供的数据库会话，事务边界由仓储管理。
        """
        self._session = session

    async def run(self, chain: MemoryChain, window_ids: Sequence[str]) -> set[str]:
        """查这些窗口里哪些已经登记过。

        Args:
            chain: 登记链。
            window_ids: 本页窗口标识。

        Returns:
            已经登记过的窗口标识；没有登记过时为空集合。
        """

        if not window_ids:
            return set()
        rows = await self._session.execute(
            select(MemoryRegistrationRow.window_id).where(
                MemoryRegistrationRow.chain == chain.value,
                MemoryRegistrationRow.window_id.in_(window_ids),
            )
        )
        return {row[0] for row in rows}
