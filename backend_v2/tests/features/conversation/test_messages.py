"""验证消息读取的排序、翻页与窗口边界。"""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import text

from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from contracts.conversation import ConversationMessage, MessagePage
from features.conversation.domain.message import MessageCursor
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.errors import InvalidInputError, NotFoundError


MOMENT = "2026-01-01T00:00:00+00:00"
WINDOW = (
    "INSERT INTO windows (window_id, conversation_id, window_seq, status, created_at, sealed_at)"
    " VALUES (:window_id, :conversation_id, :window_seq, 'sealed', :moment, :moment)"
)
TURN = (
    "INSERT INTO turns (turn_id, window_id, turn_seq, turn_state, input_version, row_version,"
    " created_at, updated_at)"
    " VALUES (:turn_id, :window_id, :turn_seq, 'complete', 1, 1, :moment, :moment)"
)
MESSAGE = (
    "INSERT INTO messages (message_id, turn_id, message_seq, role, content, created_at)"
    " VALUES (:message_id, :turn_id, :message_seq, :role, :content, :moment)"
)


async def seed_turn(database, window_id, turn_seq, messages):
    """在一个已有窗口里插入一个回合和它的消息。

    Args:
        database: 已打开的业务库。
        window_id: 所属窗口。
        turn_seq: 回合在窗口内的序号。
        messages: (序号, 角色, 正文) 的列表。
    """
    turn_id = f"{window_id}-t{turn_seq}"
    async with database.transaction() as session:
        await session.execute(
            text(TURN), {"turn_id": turn_id, "window_id": window_id, "turn_seq": turn_seq, "moment": MOMENT}
        )
        for message_seq, role, content in messages:
            await session.execute(
                text(MESSAGE),
                {
                    "message_id": f"{turn_id}-m{message_seq}",
                    "turn_id": turn_id,
                    "message_seq": message_seq,
                    "role": role,
                    "content": content,
                    "moment": MOMENT,
                },
            )


async def seed_window(database, conversation_id, window_seq):
    """插入一个空窗口并返回它的标识。

    Args:
        database: 已打开的业务库。
        conversation_id: 所属对话。
        window_seq: 对话内序号。

    Returns:
        窗口标识。
    """
    window_id = f"{conversation_id}-s{window_seq}"
    async with database.transaction() as session:
        await session.execute(
            text(WINDOW),
            {
                "window_id": window_id,
                "conversation_id": conversation_id,
                "window_seq": window_seq,
                "moment": MOMENT,
            },
        )
    return window_id


@asynccontextmanager
async def two_windows(tmp_path):
    """建一条对话，里面两段窗口各有两条消息。

    Args:
        tmp_path: 测试提供的临时目录。

    Yields:
        (已打开的业务库, 对话标识)。
    """
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation = (await build_conversation_services(database).conversations.open_conversation("c1")).conversation
        first = await seed_window(database, conversation.conversation_id, 1)
        second = await seed_window(database, conversation.conversation_id, 2)
        await seed_turn(database, first, 1, [(1, "user", "一"), (2, "character", "二")])
        await seed_turn(database, second, 1, [(1, "user", "三"), (2, "character", "四")])
        yield database, conversation.conversation_id


async def test_continuous_read_crosses_windows(tmp_path):
    async with two_windows(tmp_path) as (database, conversation_id):
        service = build_conversation_services(database).messages
        first = await service.list_messages(conversation_id, None, None, 2)
        second = await service.list_messages(conversation_id, None, first.next_cursor, 2)

    assert isinstance(first, MessagePage)
    assert all(isinstance(item, ConversationMessage) for item in first.items)
    assert [item.content for item in first.items] == ["三", "四"]
    assert first.window_id is None
    assert first.next_cursor == "2:1:1"
    assert [item.content for item in second.items] == ["一", "二"]
    assert second.next_cursor is None


async def test_window_read_is_bounded_and_reports_neighbours(tmp_path):
    async with two_windows(tmp_path) as (database, conversation_id):
        service = build_conversation_services(database).messages
        first = await service.list_messages(conversation_id, f"{conversation_id}-s1", None, 20)
        second = await service.list_messages(conversation_id, f"{conversation_id}-s2", None, 20)

    assert [item.content for item in first.items] == ["一", "二"]
    assert first.older_window_id is None
    assert first.newer_window_id == f"{conversation_id}-s2"

    assert [item.content for item in second.items] == ["三", "四"]
    assert second.older_window_id == f"{conversation_id}-s1"
    assert second.newer_window_id is None


async def test_cursor_from_one_window_does_not_reach_another(tmp_path):
    async with two_windows(tmp_path) as (database, conversation_id):
        service = build_conversation_services(database).messages
        # 游标指向第 1 段窗口最旧的一条，用它读第 2 段：只找比它更旧的，
        # 而第 1 段又不在这个窗口的范围内，所以一条都拿不到，不会把别的窗口的内容漏进来。
        page = await service.list_messages(
            conversation_id, f"{conversation_id}-s2",
            MessageCursor(window_seq=1, turn_seq=1, message_seq=1).encode(), 20,
        )

    assert page.items == ()
    assert page.next_cursor is None


async def test_empty_conversation_returns_empty_page(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        page = await services.messages.list_messages(conversation.conversation_id, None, None, 20)

    assert page.items == ()
    assert page.window_id is None
    assert page.next_cursor is None


async def test_unknown_conversation_raises_not_found(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).messages

        with pytest.raises(NotFoundError):
            await service.list_messages("missing", None, None, 20)


async def test_window_of_another_conversation_raises_not_found(tmp_path):
    async with two_windows(tmp_path) as (database, conversation_id):
        services = build_conversation_services(database)
        other = (await services.conversations.open_conversation("c2")).conversation

        with pytest.raises(NotFoundError):
            await services.messages.list_messages(other.conversation_id, f"{conversation_id}-s1", None, 20)


async def test_page_limit_is_clamped_for_callers_that_skip_the_route(tmp_path):
    async with two_windows(tmp_path) as (database, conversation_id):
        service = build_conversation_services(database).messages
        smallest = await service.list_messages(conversation_id, None, None, 0)
        largest = await service.list_messages(conversation_id, None, None, 10_000)

    assert [item.content for item in smallest.items] == ["四"]
    assert len(largest.items) == 4


def test_cursor_round_trips_and_rejects_bad_input():
    cursor = MessageCursor(window_seq=3, turn_seq=7, message_seq=11)

    assert MessageCursor.parse(cursor.encode()) == cursor

    for broken in ("3:7", "3:7:11:0", "a:b:c", "３:７:１１", " 3:7:11"):
        with pytest.raises(InvalidInputError):
            MessageCursor.parse(broken)
