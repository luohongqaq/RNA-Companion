"""负责总结阶段的正式记忆正文装填、按获知日自动附带去重日记与载荷构建。

由 `RecallSummaryService` 调用。本组件把终选编号按固定快照还原为剔除内部证据的
正式正文，受单份材料硬上限与总 Token 预算保护，并拼装发送给总结模型的载荷字典。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from typing import Any

from contracts.memory import (
    DailyMemoryDetail,
    EventCardMemoryDetail,
    SnapshotUnavailableError,
    TopicDayBlock,
    TopicMemoryDetail,
    UserProfileDetail,
)
from shared.tokens import TokenCounter

from ..config import RecallConfig
from ..diagnostics import logger
from ..branches.memory.domain.numbering import NumberedRecallItem, MemoryNumbering
from ..branches.user_profile.domain.numbering import UserProfileNumbering
from ..branches.user_profile.domain.tools import SelectedUserProfile
from ..domain.context import RecallExecutionContext
from ..domain.summary import MaterializedRecallItem, MaterializedUserProfileItem, RecallMaterialBundle
from ..branches.memory.domain.tools import SelectedMemory, SelectionKind

ReadSnapshotDaily = Callable[[str, int, str], Awaitable[DailyMemoryDetail]]
ReadSnapshotDailyByDate = Callable[[str, int, date], Awaitable[DailyMemoryDetail | None]]
ReadSnapshotEventCard = Callable[[str, int, str], Awaitable[EventCardMemoryDetail]]
ReadSnapshotTopic = Callable[[str, int, str], Awaitable[TopicMemoryDetail]]
ReadSnapshotUserProfile = Callable[[str, int, str], Awaitable[UserProfileDetail]]

class RecallSummaryInputProcessor:
    """按固定快照装填正式记忆材料、自动附带去重日记并构造总结模型请求载荷。"""

    def __init__(
        self,
        *,
        read_daily: ReadSnapshotDaily,
        read_daily_by_date: ReadSnapshotDailyByDate,
        read_event_card: ReadSnapshotEventCard,
        read_topic: ReadSnapshotTopic,
        counter: TokenCounter,
        read_user_profile: ReadSnapshotUserProfile | None = None,
        config: RecallConfig | None = None,
    ) -> None:
        """注入固定快照只读回调、分词计数器与材料预算配置。

        Args:
            read_daily: 按日记文档标识读取固定快照日记详情的回调。
            read_daily_by_date: 按日记日期读取固定快照日记详情的回调，用于自动附带日记。
            read_event_card: 按独立事件卡标识读取固定快照事件卡详情的回调。
            read_topic: 按主题标识读取固定快照主题详情的回调。
            counter: 本地分词计数器，用于控制单份与总材料 Token 预算。
            read_user_profile: 可选按用户画像标识读取固定快照公开详情的回调。
            config: 总结材料预算与附带日记篇数上限配置。
        """
        self._read_daily = read_daily
        self._read_daily_by_date = read_daily_by_date
        self._read_event_card = read_event_card
        self._read_topic = read_topic
        self._read_user_profile = read_user_profile
        self._counter = counter
        self._config = config or RecallConfig()

    async def prepare_materials(
        self,
        *,
        character_id: str,
        snapshot_version: int,
        selected_items: Sequence[SelectedMemory],
        numbering: MemoryNumbering,
        selected_user_profiles: Sequence[SelectedUserProfile] = (),
        user_profile_numbering: UserProfileNumbering | None = None,
        user_appellation: str = "对方",
    ) -> RecallMaterialBundle:
        """按重要程度装填用户画像与长期记忆正文，并在剩余预算内自动附带对应日期的去重日记。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            selected_items: 长期记忆选材分支按重要程度排列的选中项。
            numbering: 长期记忆分支临时编号映射表。
            selected_user_profiles: 用户画像选材分支按重要程度排列的选中项。
            user_profile_numbering: 用户画像分支独立临时编号映射表。
            user_appellation: 角色对用户的称呼，默认“对方”。

        Returns:
            包含长期记忆、用户画像、附带日记日期与总 Token 数的 `RecallMaterialBundle`。
        """
        budget_limit = self._config.summary_material_token_budget
        total_tokens = 0

        # 第一阶段：装填选中的长期用户画像（独立容错降级，单条或整路读取失败不阻断长期记忆）。
        materialized_profiles, total_tokens = await self._load_selected_user_profiles(
            character_id=character_id,
            snapshot_version=snapshot_version,
            selected_user_profiles=selected_user_profiles,
            user_profile_numbering=user_profile_numbering,
            current_tokens=total_tokens,
            budget_limit=budget_limit,
        )

        # 第二阶段：按提交顺序装填长期记忆显式选材（独立容错降级），显式日记优先登记日期。
        (
            materialized_items,
            included_daily_dates,
            pending_auto_daily_dates,
            total_tokens,
        ) = await self._load_selected_memories(
            character_id=character_id,
            snapshot_version=snapshot_version,
            selected_items=selected_items,
            numbering=numbering,
            current_tokens=total_tokens,
            budget_limit=budget_limit,
            user_appellation=user_appellation,
        )

        # 第三阶段：为事件卡和主题日块自动附带对应日记，与显式日记去重并受篇数和总预算保护。
        attached_items, attached_dates, skipped_dates, total_tokens = await self._attach_related_dailies(
            character_id=character_id,
            snapshot_version=snapshot_version,
            candidate_dates=pending_auto_daily_dates,
            included_daily_dates=included_daily_dates,
            current_tokens=total_tokens,
            user_appellation=user_appellation,
        )
        materialized_items.extend(attached_items)

        return RecallMaterialBundle(
            items=tuple(materialized_items),
            user_profiles=tuple(materialized_profiles),
            attached_daily_dates=attached_dates,
            skipped_daily_dates=skipped_dates,
            total_tokens=total_tokens,
        )

    async def _load_selected_user_profiles(
        self,
        *,
        character_id: str,
        snapshot_version: int,
        selected_user_profiles: Sequence[SelectedUserProfile],
        user_profile_numbering: UserProfileNumbering | None,
        current_tokens: int,
        budget_limit: int,
    ) -> tuple[list[MaterializedUserProfileItem], int]:
        """按提交顺序装填选中的长期用户画像正文；单条读取异常时独立跳过，绝不影响长期记忆。"""
        materialized_profiles: list[MaterializedUserProfileItem] = []
        total_tokens = current_tokens
        if not selected_user_profiles or user_profile_numbering is None or self._read_user_profile is None:
            return materialized_profiles, total_tokens

        for selected_profile in selected_user_profiles:
            numbered_profile = user_profile_numbering.resolve(selected_profile.id)
            if numbered_profile is None:
                logger.warning("总结装填跳过未登记用户画像编号: item_id=%s", selected_profile.id)
                continue
            try:
                profile_detail = await self._read_user_profile(
                    character_id, snapshot_version, numbered_profile.fact_id,
                )
            except (asyncio.CancelledError, SnapshotUnavailableError):
                raise
            except Exception as exc:
                logger.warning(
                    "recall.material_skipped kind=profile fact_id=%s error=%s location=%s",
                    numbered_profile.fact_id,
                    type(exc).__name__,
                    logger.location(exc),
                )
                continue

            rendered_text = profile_detail.document.render().strip()
            profile_tokens = self._counter.count(rendered_text)
            if profile_tokens > self._config.summary_item_token_limit:
                prefix_end = self._counter.find_prefix_end(
                    rendered_text, self._config.summary_item_token_limit,
                )
                rendered_text = rendered_text[:prefix_end].rstrip()
                profile_tokens = self._counter.count(rendered_text)
            if not rendered_text or total_tokens + profile_tokens > budget_limit:
                logger.warning(
                    "用户画像超出总结材料总预算，已跳过: fact_id=%s tokens=%s remaining=%s",
                    profile_detail.document_id,
                    profile_tokens,
                    budget_limit - total_tokens,
                )
                continue
            materialized_profiles.append(MaterializedUserProfileItem(
                fact_id=profile_detail.document_id,
                category_label=profile_detail.category.label(),
                name=profile_detail.name,
                rendered_text=rendered_text,
                selection_reason=selected_profile.reason,
                token_count=profile_tokens,
            ))
            total_tokens += profile_tokens

        return materialized_profiles, total_tokens

    async def _load_selected_memories(
        self,
        *,
        character_id: str,
        snapshot_version: int,
        selected_items: Sequence[SelectedMemory],
        numbering: MemoryNumbering,
        current_tokens: int,
        budget_limit: int,
        user_appellation: str,
    ) -> tuple[list[MaterializedRecallItem], set[date], list[date], int]:
        """按提交顺序装填长期记忆显式选材；单条读取异常时独立跳过，避免拖垮已选用户画像或其他材料。"""
        materialized_items: list[MaterializedRecallItem] = []
        included_daily_dates: set[date] = set()
        pending_auto_daily_dates: list[date] = []
        topic_cache: dict[str, TopicMemoryDetail] = {}
        total_tokens = current_tokens

        for selected in selected_items:
            numbered_item = numbering.resolve(selected.id)
            if numbered_item is None:
                logger.warning("总结装填跳过未登记编号: item_id=%s kind=%s", selected.id, selected.kind.value)
                continue
            try:
                item, auto_daily_date = await self._load_selected_item(
                    character_id=character_id,
                    snapshot_version=snapshot_version,
                    selected=selected,
                    numbered_item=numbered_item,
                    topic_cache=topic_cache,
                    user_appellation=user_appellation,
                )
            except (asyncio.CancelledError, SnapshotUnavailableError):
                raise
            except Exception as exc:
                logger.warning(
                    "recall.material_skipped document_id=%s kind=%s error=%s location=%s",
                    numbered_item.document_id,
                    selected.kind.value,
                    type(exc).__name__,
                    logger.location(exc),
                )
                continue

            if item is None:
                continue

            fitted_item = self._fit_item_to_budget(
                item=item,
                remaining_tokens=budget_limit - total_tokens,
                is_first_item=not materialized_items,
            )
            if fitted_item is None:
                logger.warning(
                    "显式选材超出总结材料总预算，已跳过: document_id=%s tokens=%s remaining=%s",
                    item.document_id,
                    item.token_count,
                    budget_limit - total_tokens,
                )
                continue

            materialized_items.append(fitted_item)
            total_tokens += fitted_item.token_count
            if fitted_item.kind is SelectionKind.DAILY and fitted_item.acquire_date is not None:
                included_daily_dates.add(fitted_item.acquire_date)
            if auto_daily_date is not None and auto_daily_date not in pending_auto_daily_dates:
                pending_auto_daily_dates.append(auto_daily_date)

        return materialized_items, included_daily_dates, pending_auto_daily_dates, total_tokens

    @staticmethod
    def build_summary_payload(
        *,
        context: RecallExecutionContext,
        prepared_materials: RecallMaterialBundle,
        memory_selection_summary: str = "",
        user_profile_selection_summary: str = "",
    ) -> dict[str, Any]:
        """组装发送给独立总结模型的 JSON 结构化载荷。"""
        payload: dict[str, Any] = {
            "CHARACTER_CONTEXT": context.character_background,
            "CHAT_CONTEXT": context.format_chat_context(),
            "CURRENT_INPUT": context.format_current_input(),
            "MEMORIES": prepared_materials.render_memories_text(),
        }
        # 只有本分支装填了正文，才把对应判断交给总结模型核实。
        if prepared_materials.items and memory_selection_summary:
            payload["MEMORY_SELECTION_SUMMARY"] = memory_selection_summary
        if prepared_materials.user_profiles and user_profile_selection_summary:
            payload["USER_PROFILE_SELECTION_SUMMARY"] = user_profile_selection_summary
        if prepared_materials.user_profiles:
            payload["USER_PROFILES"] = prepared_materials.render_user_profiles_text()
        return payload

    async def _load_selected_item(
        self,
        *,
        character_id: str,
        snapshot_version: int,
        selected: SelectedMemory,
        numbered_item: NumberedRecallItem,
        topic_cache: dict[str, TopicMemoryDetail],
        user_appellation: str = "对方",
    ) -> tuple[MaterializedRecallItem | None, date | None]:
        """按选材类型从固定快照读取单份正式材料，并返回可选的自动附带日记日期。"""
        if selected.kind is SelectionKind.DAILY:
            daily_detail = await self._read_daily(
                character_id, snapshot_version, numbered_item.document_id,
            )
            rendered_text = daily_detail.render(user_appellation=user_appellation).strip()
            return (
                MaterializedRecallItem(
                    kind=SelectionKind.DAILY,
                    document_id=daily_detail.document_id,
                    title=daily_detail.title,
                    acquire_date=daily_detail.memory_date,
                    rendered_text=rendered_text,
                    selection_reason=selected.reason,
                    token_count=self._counter.count(rendered_text),
                ),
                None,
            )

        if selected.kind is SelectionKind.EVENT:
            event_detail = await self._read_event_card(
                character_id, snapshot_version, numbered_item.document_id,
            )
            rendered_text = event_detail.render(user_appellation=user_appellation).strip()
            auto_daily_date = event_detail.acquire_date if selected.include_daily is not False else None
            return (
                MaterializedRecallItem(
                    kind=SelectionKind.EVENT,
                    document_id=event_detail.document_id,
                    title=event_detail.title,
                    acquire_date=event_detail.acquire_date,
                    rendered_text=rendered_text,
                    selection_reason=selected.reason,
                    token_count=self._counter.count(rendered_text),
                ),
                auto_daily_date,
            )

        topic_detail = await self._get_cached_topic(
            character_id=character_id,
            snapshot_version=snapshot_version,
            document_id=numbered_item.document_id,
            topic_cache=topic_cache,
        )

        if selected.kind is SelectionKind.TOPIC_DAY:
            day_block = self._find_topic_day_block(topic_detail, numbered_item.acquire_date)
            if day_block is None:
                logger.warning(
                    "主题日块在快照中未找到对应日期，已跳过: document_id=%s acquire_date=%s",
                    numbered_item.document_id,
                    numbered_item.acquire_date,
                )
                return None, None
            rendered_text = self._render_topic_day_material(
                topic_detail, day_block, user_appellation=user_appellation,
            )
            auto_daily_date = day_block.acquire_date if selected.include_daily is not False else None
            return (
                MaterializedRecallItem(
                    kind=SelectionKind.TOPIC_DAY,
                    document_id=topic_detail.document_id,
                    title=topic_detail.title,
                    acquire_date=day_block.acquire_date,
                    rendered_text=rendered_text,
                    selection_reason=selected.reason,
                    token_count=self._counter.count(rendered_text),
                ),
                auto_daily_date,
            )

        rendered_text = self._render_topic_overview_material(topic_detail, numbered_item)
        return (
            MaterializedRecallItem(
                kind=SelectionKind.TOPIC_OVERVIEW,
                document_id=topic_detail.document_id,
                title=topic_detail.title,
                acquire_date=None,
                rendered_text=rendered_text,
                selection_reason=selected.reason,
                token_count=self._counter.count(rendered_text),
            ),
            None,
        )

    async def _attach_related_dailies(
        self,
        *,
        character_id: str,
        snapshot_version: int,
        candidate_dates: Sequence[date],
        included_daily_dates: set[date],
        current_tokens: int,
        user_appellation: str = "对方",
    ) -> tuple[list[MaterializedRecallItem], tuple[date, ...], tuple[date, ...], int]:
        """按候选获知日顺序自动附带去重日记，并受篇数、单份上限与总预算约束。"""
        budget_limit = self._config.summary_material_token_budget
        max_attached = self._config.max_attached_dailies
        item_limit = self._config.summary_item_token_limit
        attached_items: list[MaterializedRecallItem] = []
        attached_dates: list[date] = []
        skipped_dates: list[date] = []
        total_tokens = current_tokens

        for target_date in candidate_dates:
            if target_date in included_daily_dates:
                continue
            if len(attached_dates) >= max_attached:
                skipped_dates.append(target_date)
                continue

            try:
                daily_detail = await self._read_daily_by_date(
                    character_id, snapshot_version, target_date,
                )
            except (asyncio.CancelledError, SnapshotUnavailableError):
                raise
            except Exception as exc:
                logger.warning(
                    "recall.material_skipped kind=attached_daily date=%s error=%s location=%s",
                    target_date.isoformat(),
                    type(exc).__name__,
                    logger.location(exc),
                )
                skipped_dates.append(target_date)
                continue
            if daily_detail is None:
                skipped_dates.append(target_date)
                continue

            rendered_text = daily_detail.render(user_appellation=user_appellation).strip()
            daily_tokens = self._counter.count(rendered_text)
            if daily_tokens > item_limit:
                prefix_end = self._counter.find_prefix_end(rendered_text, item_limit)
                rendered_text = rendered_text[:prefix_end].rstrip()
                daily_tokens = self._counter.count(rendered_text)
            if not rendered_text or total_tokens + daily_tokens > budget_limit:
                skipped_dates.append(target_date)
                continue

            attached_items.append(
                MaterializedRecallItem(
                    kind=SelectionKind.DAILY,
                    document_id=daily_detail.document_id,
                    title=daily_detail.title,
                    acquire_date=daily_detail.memory_date,
                    rendered_text=rendered_text,
                    selection_reason=f"按获知日 {target_date.isoformat()} 自动附带的对应日记",
                    attached_auto_daily=True,
                    token_count=daily_tokens,
                )
            )
            included_daily_dates.add(target_date)
            attached_dates.append(target_date)
            total_tokens += daily_tokens

        return attached_items, tuple(attached_dates), tuple(skipped_dates), total_tokens

    def _fit_item_to_budget(
        self,
        *,
        item: MaterializedRecallItem,
        remaining_tokens: int,
        is_first_item: bool,
    ) -> MaterializedRecallItem | None:
        """按单份材料硬上限与剩余总预算裁定是否纳入或截断当前材料。"""
        if remaining_tokens <= 0:
            return None

        item_limit = self._config.summary_item_token_limit
        effective_limit = min(item_limit, remaining_tokens) if is_first_item else item_limit
        if item.token_count <= effective_limit and item.token_count <= remaining_tokens:
            return item
        if not is_first_item and item.token_count > remaining_tokens and remaining_tokens < item_limit:
            return None

        prefix_end = self._counter.find_prefix_end(item.rendered_text, min(effective_limit, remaining_tokens))
        if prefix_end <= 0:
            return None
        truncated_text = item.rendered_text[:prefix_end].rstrip()
        if not truncated_text:
            return None
        return MaterializedRecallItem(
            kind=item.kind,
            document_id=item.document_id,
            title=item.title,
            acquire_date=item.acquire_date,
            rendered_text=truncated_text,
            selection_reason=item.selection_reason,
            attached_auto_daily=item.attached_auto_daily,
            token_count=self._counter.count(truncated_text),
        )

    async def _get_cached_topic(
        self,
        *,
        character_id: str,
        snapshot_version: int,
        document_id: str,
        topic_cache: dict[str, TopicMemoryDetail],
    ) -> TopicMemoryDetail:
        """读取固定快照下的主题详情并在单次装填内按文档标识缓存复用。"""
        cached = topic_cache.get(document_id)
        if cached is not None:
            return cached
        detail = await self._read_topic(character_id, snapshot_version, document_id)
        topic_cache[document_id] = detail
        return detail

    @staticmethod
    def _find_topic_day_block(
        topic_detail: TopicMemoryDetail, target_date: date | None,
    ) -> TopicDayBlock | None:
        """在主题全部可见日块中查找指定获知日的日块。"""
        if target_date is None:
            return None
        for block in topic_detail.document.collect_day_blocks():
            if block.acquire_date == target_date:
                return block
        return None

    @staticmethod
    def _render_topic_day_material(
        topic_detail: TopicMemoryDetail,
        day_block: TopicDayBlock,
        *,
        user_appellation: str = "对方",
    ) -> str:
        """将单个主题日块与其所属主题的定位、最新现状拼装成可供总结阅读的正文。"""
        lines = [
            f"主题定位：{topic_detail.document.topic_identity}",
            f"当前状态：{topic_detail.document.current_state.text}",
            "",
            day_block.render(topic_detail.title, user_appellation=user_appellation).strip(),
        ]
        return "\n".join(lines)

    @staticmethod
    def _render_topic_overview_material(
        topic_detail: TopicMemoryDetail, numbered_item: NumberedRecallItem,
    ) -> str:
        """按编号项记录的起止日期渲染主题时段概览正文。"""
        overview = topic_detail.document.build_overview(
            document_id=topic_detail.document_id,
            revision=topic_detail.revision,
            updated_at=topic_detail.updated_at,
            start_date=numbered_item.range_start_date,
            end_date=numbered_item.range_end_date,
        )
        lines = [
            f"主题定位：{topic_detail.document.topic_identity}",
            f"当前状态：{topic_detail.document.current_state.text}",
        ]
        if overview is not None:
            span = (
                overview.earliest_progress_date.isoformat()
                if overview.earliest_progress_date == overview.latest_progress_date
                else f"{overview.earliest_progress_date.isoformat()} 至 {overview.latest_progress_date.isoformat()}"
            )
            lines.append(f"覆盖进展日期：{span}（共 {overview.matched_block_count} 个日块）")
            if overview.segment_titles:
                lines.append(f"涉及阶段：{'、'.join(overview.segment_titles)}")
        return "\n".join(lines)
