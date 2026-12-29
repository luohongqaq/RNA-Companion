"""读取固定快照的一页画像并签发本轮短游标。

先核对游标所属的栏目和快照，再从记忆服务读取条目。游标不匹配时保留原编号表。
"""

from contracts.memory import UserProfileCategory, UserProfileListRequest
from shared.errors import InvalidInputError

from features.recall.domain.cursor import RecallCursorTable
from ..domain.numbering import UserProfileNumbering
from ..domain.tools import ReadUserProfileCategoryArguments, UserProfileCategoryPage, UserProfileRecallTool
from ..input_processor import ListSnapshotUserProfiles, UserProfileInputProcessor

_CATEGORY_CURSOR_KIND = UserProfileRecallTool.READ_USER_PROFILE_CATEGORY.value


class ReadCategoryToolHandler:
    """为一次栏目查阅分配画像编号和下一页游标。"""

    def __init__(self, list_user_profiles: ListSnapshotUserProfiles, page_size: int) -> None:
        """注入快照读取方法并固定每页条数。"""
        self._list_user_profiles = list_user_profiles
        self._page_size = page_size

    async def execute(
        self,
        *,
        character_id: str,
        snapshot_version: int,
        arguments: ReadUserProfileCategoryArguments,
        numbering: UserProfileNumbering,
        cursor_table: RecallCursorTable,
    ) -> tuple[UserProfileCategoryPage, UserProfileNumbering, RecallCursorTable]:
        """按栏目读取一页当前快照下的有效用户画像，并维护独立编号与短游标。"""
        memory_category = UserProfileCategory(arguments.category.value)
        query_binding = {"category": arguments.category.value}
        raw_cursor: str | None = None
        if arguments.cursor is not None:
            try:
                cursor_payload = cursor_table.resolve(
                    arguments.cursor,
                    expected_kind=_CATEGORY_CURSOR_KIND,
                    expected_snapshot_version=snapshot_version,
                    expected_query_binding=query_binding,
                )
            except InvalidInputError as exc:
                error_page = UserProfileCategoryPage(
                    category=arguments.category,
                    category_label=memory_category.label(),
                    errors=(str(exc),),
                )
                return error_page, numbering, cursor_table
            raw_cursor = str(cursor_payload["raw_cursor"])

        snapshot_page = await self._list_user_profiles(UserProfileListRequest(
            character_id, snapshot_version, limit=self._page_size,
            cursor=raw_cursor, category=memory_category,
        ))
        display_items, updated_numbering = UserProfileInputProcessor.build_display_items(snapshot_page.items, numbering)

        short_cursor: str | None = None
        updated_cursor_table = cursor_table
        if snapshot_page.next_cursor is not None:
            short_cursor, updated_cursor_table = cursor_table.issue(
                cursor_kind=_CATEGORY_CURSOR_KIND,
                snapshot_version=snapshot_version,
                query_binding=query_binding,
                payload={"raw_cursor": snapshot_page.next_cursor},
            )

        return (
            UserProfileCategoryPage(
                category=arguments.category,
                category_label=memory_category.label(),
                items=display_items,
                next_cursor=short_cursor,
                has_more=snapshot_page.next_cursor is not None,
            ),
            updated_numbering,
            updated_cursor_table,
        )
