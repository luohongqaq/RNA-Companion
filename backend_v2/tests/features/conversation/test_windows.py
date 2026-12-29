"""验证窗口列表的翻页、边界与命名。"""

import pytest
from sqlalchemy import text

from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from contracts.conversation import WindowPage, Window
from features.conversation.domain.window import WindowTitle
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.errors import InvalidInputError, NotFoundError


MOMENT = "2026-01-01T00:00:00+00:00"
SEALED = (
    "INSERT INTO windows (window_id, conversation_id, window_seq, status, created_at, sealed_at)"
    " VALUES (:window_id, :conversation_id, :window_seq, 'sealed', :moment, :moment)"
)


async def seed_windows(database, conversation_id, seqs):
    """插入几条已封存的窗口。

    Args:
        database: 已打开的业务库。
        conversation_id: 所属对话。
        seqs: 要插入的序号。
    """
    async with database.transaction() as session:
        for seq in seqs:
            await session.execute(
                text(SEALED),
                {
                    "window_id": f"{conversation_id}-{seq}",
                    "conversation_id": conversation_id,
                    "window_seq": seq,
                    "moment": MOMENT,
                },
            )


async def test_lists_newest_first_with_cursor(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        conversation = (await service.open_conversation("c1")).conversation
        await seed_windows(database, conversation.conversation_id, (1, 2, 3))

        first = await service.list_windows(conversation.conversation_id, None, 2)
        second = await service.list_windows(conversation.conversation_id, first.next_cursor, 2)

    assert isinstance(first, WindowPage)
    assert [item.window_seq for item in first.items] == [3, 2]
    assert first.next_cursor == 2
    assert [item.window_seq for item in second.items] == [1]
    assert second.next_cursor is None


async def test_empty_list_is_not_an_error(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        conversation = (await service.open_conversation("c1")).conversation

        page = await service.list_windows(conversation.conversation_id, None, 20)

    assert page.items == ()
    assert page.next_cursor is None


async def test_unknown_conversation_raises_not_found(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations

        with pytest.raises(NotFoundError):
            await service.list_windows("missing", None, 20)


async def test_cursor_does_not_reach_another_conversation(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        first = (await service.open_conversation("c1")).conversation
        second = (await service.open_conversation("c2")).conversation
        await seed_windows(database, first.conversation_id, (1, 2, 3))
        await seed_windows(database, second.conversation_id, (1, 2))

        # 拿 c1 的游标查 c2：游标只在所属对话内解释，查不到 c1 的任何窗口。
        page = await service.list_windows(second.conversation_id, 3, 20)

    assert [item.window_seq for item in page.items] == [2, 1]
    assert {item.window_id for item in page.items} == {
        f"{second.conversation_id}-{seq}" for seq in (1, 2)
    }


async def test_rename_keeps_other_fields(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        conversation = (await service.open_conversation("c1")).conversation
        await seed_windows(database, conversation.conversation_id, (1,))

        before = (await service.list_windows(conversation.conversation_id, None, 20)).items[0]
        renamed = await service.rename_window(
            conversation.conversation_id, before.window_id, "  第一次聊  ",
        )

    assert isinstance(renamed, Window)
    assert renamed.conversation_id == conversation.conversation_id
    assert renamed.title == "第一次聊"
    assert renamed.status == before.status
    assert renamed.created_at == before.created_at
    assert renamed.sealed_at == before.sealed_at


async def test_blank_title_clears_the_name(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        conversation = (await service.open_conversation("c1")).conversation
        await seed_windows(database, conversation.conversation_id, (1,))
        window = (await service.list_windows(conversation.conversation_id, None, 20)).items[0]

        await service.rename_window(conversation.conversation_id, window.window_id, "名字")
        cleared = await service.rename_window(conversation.conversation_id, window.window_id, "   ")

    assert cleared.title is None


async def test_rename_missing_window_raises_not_found(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        conversation = (await service.open_conversation("c1")).conversation

        with pytest.raises(NotFoundError):
            await service.rename_window(conversation.conversation_id, "missing", "名字")


async def test_rename_window_of_another_conversation_raises_not_found(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        owner = (await service.open_conversation("c1")).conversation
        other = (await service.open_conversation("c2")).conversation
        await seed_windows(database, owner.conversation_id, (1,))
        window = (await service.list_windows(owner.conversation_id, None, 20)).items[0]

        with pytest.raises(NotFoundError):
            await service.rename_window(other.conversation_id, window.window_id, "名字")


def test_title_is_trimmed_and_limited():
    assert WindowTitle.parse("  名字  ").value == "名字"
    assert WindowTitle.parse("   ").value is None
    assert WindowTitle.parse(None).value is None
    assert WindowTitle.parse("x" * WindowTitle.MAX_LENGTH).value == "x" * WindowTitle.MAX_LENGTH

    with pytest.raises(InvalidInputError):
        WindowTitle.parse("x" * (WindowTitle.MAX_LENGTH + 1))
