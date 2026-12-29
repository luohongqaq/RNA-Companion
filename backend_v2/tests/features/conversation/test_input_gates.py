"""收消息入口的拒绝条件：同一轮的用户输入累计上限。"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from features.conversation import (
    CONVERSATION_SCHEMA,
    ReplyJobSource,
    TurnInputTooLarge,
    build_conversation_services,
)
from contracts.conversation import MessageCommand
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.time import BackendTime
from tests.support.reply_inputs import CountingCounter
from tests.support.reply_service import adopt_draft


def count(path: Path, table: str) -> int:
    """读取一张表的行数。

    Args:
        path: 业务库路径。
        table: 表名。

    Returns:
        行数。
    """
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


async def adopt_one(database, conversation_id: str, request_id: str, tokens: int) -> None:
    """收一条消息并采用一条回复，把这一轮写成完整轮。

    Args:
        database: 已打开的业务库。
        conversation_id: 对话标识。
        request_id: 这条消息的请求标识。
        tokens: 这一轮的 token 数。
    """

    service = build_conversation_services(database).messages
    await service.accept_message(conversation_id, MessageCommand(request_id=request_id, content="在吗"))
    store = SQLiteReplyJobStore(database)
    source = ReplyJobSource(store)
    claimed = await source.claim((await source.scan(10))[0])
    await adopt_draft(store, claimed, ReplyDraft(content="我在。"), BackendTime.now(), tokens)


async def test_turn_input_limit_counts_every_message_in_the_turn(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database, counter=CountingCounter(), turn_input_limit=10)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        conversation_id = conversation.conversation_id
        await services.messages.accept_message(
            conversation_id, MessageCommand(request_id="r1", content="0123456789"),
        )
        with pytest.raises(TurnInputTooLarge):
            await services.messages.accept_message(
                conversation_id, MessageCommand(request_id="r2", content="再"),
            )

    assert count(path, "messages") == 1
    assert count(path, "reply_jobs") == 1
    assert count(path, "request_receipts") == 1
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT input_version FROM turns").fetchall() == [(1,)]


async def test_a_replayed_request_is_answered_before_the_limit_is_checked(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database, counter=CountingCounter(), turn_input_limit=5)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        conversation_id = conversation.conversation_id
        first = await services.messages.accept_message(
            conversation_id, MessageCommand(request_id="r1", content="abc"),
        )
        # 再算一遍就会超限；重放仍然按已保存的回执回答。
        assert await services.messages.accept_message(
            conversation_id, MessageCommand(request_id="r1", content="abc"),
        ) == first

    assert count(path, "messages") == 1


async def test_a_window_past_the_hard_line_still_accepts_a_new_turn(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        conversation_id = conversation.conversation_id
        await adopt_one(database, conversation_id, "r1", tokens=8_000)
        # 交接在上一轮采用时处理；收消息只受单轮上限约束。
        await services.messages.accept_message(
            conversation_id, MessageCommand(request_id="r2", content="在吗"),
        )

    assert count(path, "turns") == 2