"""为在线召回提供固定版本的记忆目录、正文和历史清理能力。

Recall 在首屏查询前取得角色目录版本，后续翻页和展开始终传入同一版本。
仓储在读取正文的会话里检查版本范围。清理前还要确认没有召回依赖待删区间。
"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import TypeVar

from contracts.memory import (
    DailyMemoryDetail, DailyMemoryDetailPage, DailyMemoryPage,
    EventCardMemoryDetail, EventCardMemoryPage, EventCardMemorySearchPage,
    DateFilterKind, MemorySnapshotCoverage, MemorySnapshotVersion,
    SnapshotCleanupResult, TopicDayBlockSearchPage, TopicMemoryDetail,
    TopicMemoryPage, TopicOverviewPage, TopicTimelineRequest, KeywordSearchRequest, SnapshotListRequest,
    TopicTimelinePage, UserProfileCategory, UserProfileDetail,
    UserProfileListRequest, UserProfilePage,
)
from shared.errors import InvalidInputError
from shared.time import BackendTime

from .domain.pagination import (
    DEFAULT_PAGE_SIZE, SnapshotCursor, check_page_limit, normalize_literal_terms, require_id,
)
from .domain.snapshot import SnapshotMemoryType
from .memory_store import MemoryStore

ReadEarliestPinnedVersion = Callable[[str], Awaitable[int | None]]
_OCCURRENCE_FALLBACK_REASON = "按发生日未找到记录，已改按获知日查询。"
_PageItem = TypeVar("_PageItem")
_SearchPage = TypeVar("_SearchPage", EventCardMemorySearchPage, TopicOverviewPage, TopicDayBlockSearchPage)


class MemorySnapshotService:
    """按固定的角色目录版本浏览记忆，并保护尚需恢复的历史版本。"""

    def __init__(
        self, store: MemoryStore, *, read_earliest_pinned_version: ReadEarliestPinnedVersion | None = None,
    ) -> None:
        """绑定仓储和召回引用查询能力。

        Args:
            store: 正式记忆和版本区间共用的仓储。
            read_earliest_pinned_version: 返回最早依赖版本。无引用返回 None，
                初始化中返回 0。未接入该能力时允许查询，禁止删除。
        """
        self._store = store
        self._read_earliest_pinned_version = read_earliest_pinned_version

    async def get_snapshot_version(self, character_id: str) -> MemorySnapshotVersion:
        """读取角色的当前目录版本和最早可读版本，空目录版本为 0。

        Args:
            character_id: 所属角色标识。

        Returns:
            角色当前的目录版本水位及最早可读下限。
        """
        return await self._store.read_snapshot_version(require_id(character_id, "角色标识"))

    async def read_snapshot_coverage(
        self, character_id: str, snapshot_version: int,
    ) -> MemorySnapshotCoverage:
        """读取指定快照版本下三类正式记忆的数量与时间覆盖范围。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。

        Returns:
            包含日记、独立事件卡与主题数量及日期范围的 `MemorySnapshotCoverage`。
        """
        if type(snapshot_version) is not int or snapshot_version < 0:
            raise InvalidInputError("快照版本号必须为非负整数。")
        return await self._store.read_snapshot_coverage(
            require_id(character_id, "角色标识"), snapshot_version,
        )

    async def list_snapshot_dailies(
        self, character_id: str, snapshot_version: int, *, limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None, start_date: date | None = None, end_date: date | None = None,
    ) -> DailyMemoryPage:
        """按归属日期从晚到早浏览快照中的日记。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            limit: 单页数量，范围 1–100。
            cursor: 上一页返回的游标，首页省略。
            start_date: 最早日期，含当天。
            end_date: 最晚日期，含当天。

        Returns:
            日记摘要和绑定原日期范围的下一页游标。
        """
        character_id = require_id(character_id, "角色标识")
        check_page_limit(limit)
        daily_cursor = SnapshotCursor(SnapshotMemoryType.DAILY, character_id, snapshot_version, start_date, end_date)
        items, has_more = await self._store.list_snapshot_dailies(
            character_id, snapshot_version, limit, cursor=daily_cursor.decode_date(cursor),
            start_date=start_date, end_date=end_date,
        )
        next_cursor = daily_cursor.encode(items[-1].memory_date, items[-1].document_id) if has_more else None
        return DailyMemoryPage(items=items, next_cursor=next_cursor)

    async def list_snapshot_event_cards(
        self, request: SnapshotListRequest,
    ) -> EventCardMemoryPage:
        """按获知日期从晚到早浏览快照中仍可独立阅读的事件卡。

        Args:
            request: 角色快照、获知日范围和目录分页条件。

        Returns:
            事件卡摘要和绑定原日期范围的下一页游标。
        """
        character_id = require_id(request.character_id, "角色标识")
        check_page_limit(request.limit)
        card_cursor = SnapshotCursor(
            SnapshotMemoryType.EVENT, character_id, request.snapshot_version, request.start_date, request.end_date,
        )
        items, has_more = await self._store.list_snapshot_event_cards(
            character_id, request.snapshot_version, request.limit, cursor=card_cursor.decode_date(request.cursor),
            start_date=request.start_date, end_date=request.end_date,
        )
        next_cursor = card_cursor.encode(items[-1].acquire_date, items[-1].document_id) if has_more else None
        return EventCardMemoryPage(items=items, next_cursor=next_cursor)

    async def list_snapshot_topics(
        self, character_id: str, snapshot_version: int, *, limit: int = DEFAULT_PAGE_SIZE,
        cursor: str | None = None,
    ) -> TopicMemoryPage:
        """按快照中的更新时间从新到旧浏览主题。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            limit: 单页数量，范围 1–100。
            cursor: 上一页返回的游标，首页省略。

        Returns:
            主题摘要和绑定原快照的下一页游标。
        """
        character_id = require_id(character_id, "角色标识")
        check_page_limit(limit)
        topic_cursor = SnapshotCursor(SnapshotMemoryType.TOPIC, character_id, snapshot_version)
        items, has_more = await self._store.list_snapshot_topics(
            character_id, snapshot_version, limit, cursor=topic_cursor.decode_topic(cursor),
        )
        next_cursor = topic_cursor.encode(items[-1].updated_at, items[-1].document_id) if has_more else None
        return TopicMemoryPage(items=items, next_cursor=next_cursor)

    async def count_user_profiles_by_category(
        self, character_id: str, snapshot_version: int,
    ) -> dict[UserProfileCategory, int]:
        """统计固定快照中各栏目的有效画像数量，空栏目省略。"""
        return await self._store.count_user_profiles_by_category(
            require_id(character_id, "角色标识"), snapshot_version,
        )

    async def list_snapshot_user_profiles(
        self, request: UserProfileListRequest,
    ) -> UserProfilePage:
        """按快照中的时间从新到旧浏览指定栏目的有效用户画像目录。

        Args:
            request: 角色、快照版本、可选栏目和分页条件，每页 1–100 条。

        Returns:
            有效用户画像目录摘要和绑定原栏目条件的下一页游标。
        """
        character_id = require_id(request.character_id, "角色标识")
        snapshot_version = request.snapshot_version
        category = request.category
        check_page_limit(request.limit)
        if category is not None and not isinstance(category, UserProfileCategory):
            raise InvalidInputError("用户画像栏目必须为合法的 UserProfileCategory 枚举值。")
        scope_view = f"profile_list:{category.value if category else '*'}"
        profile_cursor = SnapshotCursor(
            SnapshotMemoryType.PROFILE,
            character_id,
            snapshot_version,
            view=scope_view,
        )
        items, has_more = await self._store.list_snapshot_user_profiles(
            character_id,
            snapshot_version,
            request.limit,
            cursor=profile_cursor.decode_timestamp(request.cursor),
            category=category,
        )
        next_cursor = profile_cursor.encode(items[-1].updated_at, items[-1].document_id) if has_more else None
        return UserProfilePage(items=items, next_cursor=next_cursor)

    async def get_snapshot_user_profile(
        self, character_id: str, snapshot_version: int, fact_id: str,
    ) -> UserProfileDetail:
        """读取固定目录版本对应的单条用户画像详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            fact_id: 用户画像文档标识。

        Returns:
            通过指纹校验的用户画像公开详情。
        """
        return await self._store.read_snapshot_user_profile_detail(
            require_id(character_id, "角色标识"), snapshot_version, require_id(fact_id, "用户画像标识"),
        )

    async def get_snapshot_daily(
        self, character_id: str, snapshot_version: int, document_id: str,
    ) -> DailyMemoryDetail:
        """读取角色在指定目录版本可见的日记正文，缺失时不回退到最新版。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            document_id: 正式日记文档标识。

        Returns:
            不含内部来源与证据原话的日记公开详情。
        """
        return await self._store.read_snapshot_daily_detail(
            require_id(character_id, "角色标识"), snapshot_version, require_id(document_id, "文档标识"),
        )

    async def get_snapshot_daily_by_date(
        self, character_id: str, snapshot_version: int, memory_date: date,
    ) -> DailyMemoryDetail | None:
        """按确切归属日期读取快照中可见的正式日记，当天无日记返回 None。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            memory_date: 目标日记归属日期。

        Returns:
            当天日记的公开详情；该日无日记时返回 None。

        Raises:
            InvalidInputError: 角色标识为空或日期类型非法。
            SnapshotUnavailableError: 目录版本不可用或对应历史正文缺失。
        """
        if type(memory_date) is not date:
            raise InvalidInputError("日记日期必须为合法日期。")
        return await self._store.read_snapshot_daily_by_date(
            require_id(character_id, "角色标识"), snapshot_version, memory_date,
        )

    async def list_snapshot_daily_details(
        self, request: SnapshotListRequest,
    ) -> DailyMemoryDetailPage:
        """按归属日期从晚到早分页读取快照中的完整正式日记正文。

        Args:
            request: 角色快照、日记归属日范围和目录分页条件。

        Returns:
            完整日记详情和绑定原日期范围的下一页游标。
        """
        character_id = require_id(request.character_id, "角色标识")
        check_page_limit(request.limit)
        daily_cursor = SnapshotCursor(
            SnapshotMemoryType.DAILY, character_id, request.snapshot_version, request.start_date, request.end_date,
        )
        items, has_more = await self._store.list_snapshot_daily_details(
            character_id,
            request.snapshot_version,
            request.limit,
            cursor=daily_cursor.decode_date(request.cursor),
            start_date=request.start_date,
            end_date=request.end_date,
        )
        next_cursor = daily_cursor.encode(items[-1].memory_date, items[-1].document_id) if has_more else None
        return DailyMemoryDetailPage(items=items, next_cursor=next_cursor)

    async def search_snapshot_dailies(
        self, request: KeywordSearchRequest,
    ) -> DailyMemoryDetailPage:
        """在固定快照内按日期范围和关键词倒序查找正式日记。

        多个关键词采用大小写不敏感 OR 匹配，只在标题与五栏公开正文中检索，
        不依赖向量库，不匹配已剔除的内部来源回合或证据原话。

        Args:
            request: 角色快照、关键词、日记归属日范围和分页条件。

        Returns:
            命中的完整日记详情和绑定原查询条件的下一页游标。
        """
        character_id = require_id(request.character_id, "角色标识")
        check_page_limit(request.limit)
        normalized_terms = normalize_literal_terms(request.literal_terms)
        search_cursor = SnapshotCursor(
            SnapshotMemoryType.DAILY,
            character_id,
            request.snapshot_version,
            request.start_date,
            request.end_date,
            literal_terms=normalized_terms,
        )
        items, has_more = await self._store.search_snapshot_dailies(
            character_id,
            request.snapshot_version,
            normalized_terms,
            request.limit,
            cursor=search_cursor.decode_date(request.cursor),
            start_date=request.start_date,
            end_date=request.end_date,
        )
        next_cursor = search_cursor.encode(items[-1].memory_date, items[-1].document_id) if has_more else None
        return DailyMemoryDetailPage(items=items, next_cursor=next_cursor)

    async def get_snapshot_event_card(
        self, character_id: str, snapshot_version: int, card_id: str,
    ) -> EventCardMemoryDetail:
        """读取指定目录版本中可以独立展示的事件卡。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            card_id: 正式事件卡标识。

        Returns:
            已排除被更正条目与内部证据的独立事件卡公开详情。
        """
        return await self._store.read_snapshot_event_card_detail(
            require_id(character_id, "角色标识"), snapshot_version, require_id(card_id, "事件卡标识"),
        )

    async def get_snapshot_topic(
        self, character_id: str, snapshot_version: int, topic_id: str,
    ) -> TopicMemoryDetail:
        """读取固定目录版本对应的主题正文和分段。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            topic_id: 正式主题标识。

        Returns:
            仅含有效可见条目与可见分段的主题公开详情。
        """
        return await self._store.read_snapshot_topic_detail(
            require_id(character_id, "角色标识"), snapshot_version, require_id(topic_id, "主题标识"),
        )

    async def read_snapshot_topic_timeline(
        self, request: TopicTimelineRequest,
    ) -> TopicTimelinePage:
        """沿目录入口或指定日块按阶段或前后方向翻阅主题日块，支持一路翻到最早日块。

        Args:
            request: 主题、锚点、方向及范围内的日块偏移。续页沿用原始锚点。

        Returns:
            本页日块和下一页起点。当前范围读完时 next_offset 为 None。

        Raises:
            InvalidInputError: 参数越界或未提供 anchor_date 却指定 direction。
        """
        check_page_limit(request.limit)
        anchor_date, direction = request.anchor_date, request.direction
        if type(request.offset) is not int or request.offset < 0:
            raise InvalidInputError("日块偏移量 offset 必须为非负整数。")
        if anchor_date is not None and type(anchor_date) is not date:
            raise InvalidInputError("翻阅起点 anchor_date 必须为合法日期。")
        if anchor_date is None and direction is not None:
            raise InvalidInputError("指定翻阅方向时必须提供 anchor_date。")

        detail = await self.get_snapshot_topic(request.character_id, request.snapshot_version, request.topic_id)
        return detail.document.read_day_blocks(
            document_id=detail.document_id, revision=detail.revision,
            anchor_date=anchor_date, direction=direction, offset=request.offset, limit=request.limit,
        )

    async def search_snapshot_event_cards(
        self, request: KeywordSearchRequest,
    ) -> EventCardMemorySearchPage:
        """在固定快照内按日期口径和可选关键词检索独立事件卡。

        首页按发生日未命中且指定了日期范围时，自动改按获知日兜底查询并附带原因说明，
        避免调用方为此额外发起一轮请求。

        Args:
            request: 角色快照、可选关键词、日期范围和事件卡分页条件。

        Returns:
            命中的独立事件卡详情、下一页游标、实际生效口径及可选兜底原因。
        """
        character_id = require_id(request.character_id, "角色标识")
        check_page_limit(request.limit)
        normalized_terms = normalize_literal_terms(request.literal_terms) if request.literal_terms else ()
        return await self._query_with_occurrence_fallback(
            page_type=EventCardMemorySearchPage,
            kind=SnapshotMemoryType.EVENT,
            view="event_search",
            character_id=character_id,
            request=request,
            literal_terms=normalized_terms,
            fetch=lambda decoded, basis: self._store.search_snapshot_event_cards(
                character_id,
                request.snapshot_version,
                request.limit,
                literal_terms=normalized_terms,
                cursor=decoded,
                start_date=request.start_date,
                end_date=request.end_date,
                date_basis=basis,
            ),
            cursor_key=lambda item: (item.acquire_date, item.document_id),
        )

    async def list_snapshot_topic_overviews(
        self, request: SnapshotListRequest,
    ) -> TopicOverviewPage:
        """按日期范围和日期口径盘点固定快照中有进展的正式主题概览。

        首页按发生日未命中且指定了日期范围时，自动改按获知日兜底查询并附带原因说明。

        Args:
            request: 角色快照、日期口径与主题目录分页条件。

        Returns:
            主题时段概览页、下一页游标、实际生效口径及可选兜底原因。
        """
        character_id = require_id(request.character_id, "角色标识")
        check_page_limit(request.limit)
        return await self._query_with_occurrence_fallback(
            page_type=TopicOverviewPage,
            kind=SnapshotMemoryType.TOPIC,
            view="topic_overview",
            character_id=character_id,
            request=request,
            literal_terms=(),
            fetch=lambda decoded, basis: self._store.list_snapshot_topic_overviews(
                character_id,
                request.snapshot_version,
                request.limit,
                cursor=decoded,
                start_date=request.start_date,
                end_date=request.end_date,
                date_basis=basis,
            ),
            cursor_key=lambda item: (item.latest_progress_date, item.document_id),
        )

    async def search_snapshot_topic_day_blocks(
        self, request: KeywordSearchRequest,
    ) -> TopicDayBlockSearchPage:
        """在固定快照内按日期口径和关键词倒序检索命中的主题日块。

        首页按发生日未命中且指定了日期范围时，自动改按获知日兜底查询并附带原因说明。

        Args:
            request: 角色快照、非空关键词、日期口径与日块分页条件。

        Returns:
            命中的主题日块页、下一页游标、实际生效口径及可选兜底原因。
        """
        character_id = require_id(request.character_id, "角色标识")
        check_page_limit(request.limit)
        normalized_terms = normalize_literal_terms(request.literal_terms)
        return await self._query_with_occurrence_fallback(
            page_type=TopicDayBlockSearchPage,
            kind=SnapshotMemoryType.TOPIC,
            view="topic_day_search",
            character_id=character_id,
            request=request,
            literal_terms=normalized_terms,
            fetch=lambda decoded, basis: self._store.search_snapshot_topic_day_blocks(
                character_id,
                request.snapshot_version,
                normalized_terms,
                request.limit,
                cursor=decoded,
                start_date=request.start_date,
                end_date=request.end_date,
                date_basis=basis,
            ),
            cursor_key=lambda item: (item.day_block.acquire_date, item.document_id),
        )

    async def _query_with_occurrence_fallback(
        self,
        *,
        page_type: type[_SearchPage],
        kind: SnapshotMemoryType,
        view: str,
        character_id: str,
        request: SnapshotListRequest,
        literal_terms: tuple[str, ...],
        fetch: Callable[[tuple[date, str] | None, DateFilterKind], Awaitable[tuple[tuple[_PageItem, ...], bool]]],
        cursor_key: Callable[[_PageItem], tuple[date, str]],
    ) -> _SearchPage:
        """执行带日期口径与游标绑定的分页查询，并在首页按发生日无命中时自动兜底获知日。

        Args:
            page_type: 与本次查询对应的公开分页结果类型。
            kind: 快照记忆类型。
            view: 区分不同查询视图的游标签名。
            character_id: 所属角色标识。
            request: 固定快照、筛选条件与实际续页位置。
            literal_terms: 已规范化的关键词元组。
            fetch: 实际查询仓储的回调。
            cursor_key: 从末条结果提取 `(日期, 文档标识)` 的回调。

        Returns:
            包含下一页游标、实际日期口径及可选兜底原因的查询页。
        """
        snapshot_version = request.snapshot_version
        cursor, date_basis = request.cursor, request.date_basis
        start_date, end_date = request.start_date, request.end_date
        page_cursor = SnapshotCursor(
            kind,
            character_id,
            snapshot_version,
            start_date,
            end_date,
            literal_terms=literal_terms,
            date_basis=date_basis,
            view=view,
        )
        decoded_cursor = page_cursor.decode_date(cursor)
        items, has_more = await fetch(decoded_cursor, date_basis)

        effective_basis = date_basis
        fallback_reason: str | None = None
        # 仅在首页按发生日且指定日期范围仍无结果时，改按获知日兜底并告知调用方。
        if (
            not items
            and cursor is None
            and date_basis is DateFilterKind.OCCURRENCE
            and (start_date is not None or end_date is not None)
        ):
            effective_basis = DateFilterKind.ACQUIRE
            fallback_reason = _OCCURRENCE_FALLBACK_REASON
            # 续页只改变生效的日期口径，其他查询条件必须和首页一致。
            page_cursor = replace(page_cursor, date_basis=effective_basis)
            items, has_more = await fetch(None, effective_basis)

        if has_more and items:
            order_date, document_id = cursor_key(items[-1])
            next_cursor: str | None = page_cursor.encode(order_date, document_id)
        else:
            next_cursor = None
        return page_type(
            items=items, next_cursor=next_cursor, effective_date_basis=effective_basis,
            fallback_reason=fallback_reason,
        )

    async def cleanup_snapshot_history(
        self, character_id: str, *, now: datetime | None = None, batch_size: int = 500,
    ) -> SnapshotCleanupResult:
        """清理失效超过 24 小时且不再被召回依赖的目录区间。

        Args:
            character_id: 本次清理的角色标识。
            now: 用于计算保留期限的时间，默认取后端当前时间。
            batch_size: 单个写事务最多删除的区间数量。

        Returns:
            本批删除行数和清理后的最早可读版本。

        Raises:
            InvalidInputError: 引用查询返回非法版本。
        """
        character_id = require_id(character_id, "角色标识")
        # 先固定上限，随后启动的新召回只会取得这个版本或更新的版本。
        versions = await self._store.read_snapshot_version(character_id)
        unchanged = SnapshotCleanupResult(
            character_id=character_id, deleted_rows=0, oldest_available_version=versions.oldest_available_version,
        )
        if self._read_earliest_pinned_version is None or versions.current_version == 0:
            return unchanged

        # 回调失败直接向外传播。只有明确返回 None 才表示没有活跃引用。
        earliest_pinned_version = await self._read_earliest_pinned_version(character_id)
        safe_bound = versions.current_version
        if earliest_pinned_version is not None:
            if type(earliest_pinned_version) is not int or earliest_pinned_version < 0:
                raise InvalidInputError("活跃依赖版本号必须为非负整数。")
            if earliest_pinned_version == 0:
                return unchanged
            safe_bound = min(safe_bound, earliest_pinned_version)

        return await self._store.cleanup_snapshot_history(
            character_id, safe_version_bound=safe_bound, now=now or BackendTime.now(),
            retention=timedelta(hours=24), batch_size=batch_size,
        )

    async def cleanup_all_snapshot_histories(
        self, *, now: datetime | None = None, batch_size: int = 500,
    ) -> tuple[SnapshotCleanupResult, ...]:
        """遍历所有存在目录版本的角色，依次清理可回收的过期快照历史区间。

        Args:
            now: 用于计算保留期限的时间，默认取后端当前时间。
            batch_size: 每个角色单次写事务最多删除的区间数量。

        Returns:
            各角色的清理结果元组；未注入活跃引用查询回调时返回空元组。
        """
        if self._read_earliest_pinned_version is None:
            return ()
        current_time = now or BackendTime.now()
        character_ids = await self._store.list_character_ids_with_snapshots()
        results = [
            await self.cleanup_snapshot_history(
                character_id, now=current_time, batch_size=batch_size,
            )
            for character_id in character_ids
        ]
        return tuple(results)
