"""读取画像目录并构造首屏与栏目页的模型输入。

首屏只探测一页。超过直出上限时，数据库按快照统计栏目数量，模型读到具体条目后才分配编号。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from contracts.memory import UserProfileCategory, UserProfileListItem, UserProfileListRequest, UserProfilePage
from shared.llm import LlmMessage

from features.recall.config import RecallConfig
from features.recall.domain.context import RecallExecutionContext
from .domain.numbering import UserProfileNumbering
from .domain.selection import UserProfileInitialScreen
from .domain.tools import (
    RecallUserProfileCategory, UserProfileCategorySummary, UserProfileDisplayItem,
)

ListSnapshotUserProfiles = Callable[[UserProfileListRequest], Awaitable[UserProfilePage]]
CountByCategory = Callable[[str, int], Awaitable[dict[UserProfileCategory, int]]]

_SKILL_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "user-profile-selection" / "SKILL.md"


class UserProfileInputProcessor:
    """把正式画像转换为模型可见的编号和栏目材料。"""

    def __init__(
        self, list_user_profiles: ListSnapshotUserProfiles, count_by_category: CountByCategory,
        config: RecallConfig,
    ) -> None:
        """绑定固定快照的目录、统计能力和选材配置。"""
        self._list_user_profiles = list_user_profiles
        self._count_by_category = count_by_category
        self._config = config
        self._skill_template = _SKILL_PROMPT_PATH.read_text(encoding="utf-8").strip()

    async def load_initial_screen(
        self,
        character_id: str,
        snapshot_version: int,
    ) -> UserProfileInitialScreen:
        """为本轮创建独立编号表，目录超限时只展示栏目统计。

        Args:
            character_id: 当前角色。
            snapshot_version: 整次召回共用的目录版本。

        Returns:
            直出条目或栏目概览，以及本分支的编号表。
        """
        numbering = UserProfileNumbering()
        inline_limit = self._config.user_profile_inline_directory_limit
        first_page = await self._list_user_profiles(UserProfileListRequest(
            character_id, snapshot_version, limit=inline_limit,
        ))
        if first_page.next_cursor is None:
            items, numbering = self.build_display_items(first_page.items, numbering)
            return UserProfileInitialScreen(numbering=numbering, items=items)

        # 首屏未展示具体画像，不能让模型提前提交这些条目的编号。
        counts = await self._count_by_category(character_id, snapshot_version)
        overview = tuple(
            UserProfileCategorySummary(
                category=RecallUserProfileCategory(category.value),
                label=category.label(),
                count=counts.get(category, 0),
            )
            for category in UserProfileCategory
        )
        return UserProfileInitialScreen(numbering=numbering, categories=overview)

    def build_initial_messages(
        self,
        *,
        context: RecallExecutionContext,
        recent_hints: Sequence[str],
        inline_items: tuple[UserProfileDisplayItem, ...],
        category_overview: tuple[UserProfileCategorySummary, ...],
    ) -> list[LlmMessage]:
        """组装系统提示词与首屏结构化用户载荷。"""
        system_prompt = context.render_user_name(self._skill_template)
        payload: dict[str, Any] = {
            "CHARACTER_CONTEXT": context.character_background,
            "CHAT_CONTEXT": context.format_chat_context(),
            "CURRENT_INPUT": context.format_current_input(),
            "MAX_SELECTED_ITEMS": self._config.user_profile_selection_max_items,
        }
        if recent_hints:
            payload["RECENT_USER_PROFILE_HINTS"] = list(recent_hints)
        if inline_items:
            payload["USER_PROFILE_DIRECTORY"] = [item.to_payload() for item in inline_items]
        else:
            payload["USER_PROFILE_CATEGORY_OVERVIEW"] = [entry.to_payload() for entry in category_overview]

        return [
            LlmMessage("system", system_prompt),
            LlmMessage("user", json.dumps(payload, ensure_ascii=False, separators=(",", ":"))),
        ]

    @staticmethod
    def build_display_items(
        items: tuple[UserProfileListItem, ...],
        numbering: UserProfileNumbering,
    ) -> tuple[tuple[UserProfileDisplayItem, ...], UserProfileNumbering]:
        """为快照用户画像条目分配或复用本分支独立编号，并构造模型可见列表。"""
        display_items: list[UserProfileDisplayItem] = []
        current_numbering = numbering
        for item in items:
            user_profile_category = RecallUserProfileCategory(item.category.value)
            item_id, current_numbering = current_numbering.allocate(
                fact_id=item.document_id,
                revision=item.revision,
                category=user_profile_category,
                name=item.name,
            )
            display_items.append(UserProfileDisplayItem(
                id=item_id,
                category=user_profile_category,
                category_label=item.category.label(),
                name=item.name,
                statement=item.statement,
                usage_scenarios=item.usage_scenarios,
            ))
        return tuple(display_items), current_numbering
