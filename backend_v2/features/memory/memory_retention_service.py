"""按单角色用户活跃日临界线冷却到期独立事件卡。

由应用容器装配并在启动及低频维护轮询时触发。通过单角色最近 24 个用户活跃日
算出唯一临界日期 `cutoff_date`，再用单条 SQL 只取出跨过临界线的热池可遗忘
独立事件卡，并排除近期在线召回仍使用过的卡片后，在同一事务内转入冷池并关闭
MVCC 活跃快照区间。回复主链路无需做任何额外写入。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime

from shared.time import BackendTime

from .domain.event.retention import ActiveDays, EventCardRetentionPolicy
from .memory_store import MemoryStore

# 按单角色查询截至指定日期（含当天）最近 limit 个用户发言当地日期的只读回调。
ListUserActiveDays = Callable[[str, date, int], Awaitable[tuple[date, ...]]]
# 按单角色查询自指定 UTC 时间点以来已完成召回中选中的独立事件卡标识集合的只读回调。
ListRecentlyUsedEventCardIds = Callable[..., Awaitable[frozenset[str]]]
NowSource = Callable[[], datetime]

logger = logging.getLogger("rna_companion.memory.retention")


class MemoryRetentionService:
    """按单角色临界活跃日管理独立事件卡的冷热池冷却。"""

    def __init__(
        self,
        store: MemoryStore,
        *,
        list_user_active_days: ListUserActiveDays,
        list_recently_used_event_card_ids: ListRecentlyUsedEventCardIds | None = None,
        now: NowSource | None = None,
    ) -> None:
        """注入记忆仓储、单角色活跃日回调与近期召回命中事件卡回调。

        Args:
            store: 负责按临界日查到期卡、落库冷池及推进快照版本的记忆仓储。
            list_user_active_days: 按单角色查询用户发言当地日期的只读回调（由对话模块提供）。
            list_recently_used_event_card_ids: 按单角色查询近期召回已用事件卡集合的只读回调
                （由召回模块提供）；省略时视为无近期召回命中。
            now: 可选当前时间提供方，测试可固定时钟。
        """
        self._store = store
        self._list_user_active_days = list_user_active_days
        self._list_recently_used_event_card_ids = list_recently_used_event_card_ids
        self._clock = now or BackendTime.now
        self._maintenance_lock = asyncio.Lock()

    async def cool_character_event_cards(
        self,
        character_id: str,
        *,
        today: date | None = None,
    ) -> int:
        """评估并冷却单个角色已跨过 24 个活跃日临界线的可遗忘独立事件卡。

        Args:
            character_id: 目标角色标识。
            today: 可选评估日期（后端当地日期），省略时取当前后端当地日期。

        Returns:
            本次实际转入冷池并从活跃快照移除的事件卡条数。
        """
        now = self._clock()
        check_date = today or BackendTime.local(now).date()

        # 1. 取该角色截至今天的最近 24 个用户活跃日；不足 24 天不可能有卡片到期，直接跳过。
        raw_days = await self._list_user_active_days(
            character_id,
            check_date,
            EventCardRetentionPolicy.COLD_AFTER_ACTIVE_DAYS,
        )
        cutoff_date = EventCardRetentionPolicy.cooling_cutoff_date(ActiveDays.of(raw_days))
        if cutoff_date is None:
            return 0

        # 2. 用单条 SQL 只捞出获知日严格早于临界日的候选卡片，不扫描未到期热池卡片。
        candidate_ids = await self._store.list_expired_forgettable_event_card_ids(
            character_id,
            cutoff_date=cutoff_date,
        )
        if not candidate_ids:
            return 0

        # 3. 排除自临界日当地零点以来仍被在线召回选中的卡片（相当于被回忆起而自动续期）。
        if self._list_recently_used_event_card_ids is not None:
            cutoff_utc = BackendTime.utc(BackendTime.local(cutoff_date))
            recently_used = await self._list_recently_used_event_card_ids(
                character_id,
                since=cutoff_utc,
            )
            expired_ids = tuple(
                card_id for card_id in candidate_ids if card_id not in recently_used
            )
        else:
            expired_ids = candidate_ids

        if not expired_ids:
            return 0

        # 4. 在同一写事务内移入冷池并关闭活跃快照区间。
        result = await self._store.cool_event_cards(character_id, expired_ids, now)
        cooled_count = len(result.cooled_card_ids)
        if cooled_count > 0:
            logger.info(
                "memory.retention_cooled character_id=%s cutoff_date=%s cooled_count=%s snapshot_version=%s",
                character_id,
                cutoff_date.isoformat(),
                cooled_count,
                result.snapshot_version,
            )
        return cooled_count

    async def cool_all_characters(self, *, today: date | None = None) -> int:
        """串行检查所有存在可遗忘热池独立事件卡的角色并冷却到期卡片。

        内置互斥锁避免启动维护与后台轮询并发重复扫描。

        Args:
            today: 可选评估日期（后端当地日期），省略时取当前后端当地日期。

        Returns:
            本轮全部角色累计转入冷池的事件卡总数。
        """
        async with self._maintenance_lock:
            character_ids = await self._store.list_retention_character_ids()
            total_cooled = 0
            for character_id in character_ids:
                total_cooled += await self.cool_character_event_cards(character_id, today=today)
            return total_cooled
