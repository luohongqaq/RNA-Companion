"""验证收消息事务：建窗口、推进回合、写回执和任务。"""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from contracts.conversation import AcceptedMessage, MessageCommand
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.errors import IdempotencyConflictError, InvalidStateError, NotFoundError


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


def test_command_matches_pre_migration_fingerprint():
    command = MessageCommand(
        request_id="r1", content="hello", character_id="c1",
        client_created_at=datetime.fromisoformat("2026-12-09T08:00:00+08:00"),
    )
    assert command.fingerprint("chat-1") == (
        "30e9f886955cf242948a2d808357e36a91d14ab613a4074873313d9f41e9e85e"
    )


def test_pre_migration_receipt_round_trip():
    snapshot = {
        "request_id": "r1", "message_id": "m1", "turn_id": "t1", "input_version": 2,
        "job_id": "j1", "save_state": "saved", "generation_state": "ready",
    }
    accepted = AcceptedMessage.from_snapshot(snapshot)
    assert accepted == AcceptedMessage("r1", "m1", "t1", 2, "j1", "saved", "ready")
    assert accepted.to_snapshot() == snapshot


async def test_first_message_creates_window_turn_message_job_and_receipt(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        accepted = await services.messages.accept_message(
            conversation.conversation_id, MessageCommand(request_id="r1", content="你好"),
        )

    assert isinstance(accepted, AcceptedMessage)
    assert accepted.input_version == 1
    assert accepted.save_state == "saved"
    assert accepted.generation_state == "ready"
    assert count(path, "windows") == 1
    assert count(path, "turns") == 1
    assert count(path, "messages") == 1
    assert count(path, "reply_jobs") == 1
    assert count(path, "request_receipts") == 1

    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT role, content FROM messages").fetchall() == [("user", "你好")]
        assert connection.execute("SELECT state FROM reply_jobs").fetchall() == [("ready",)]
        assert connection.execute("SELECT input_version FROM turns").fetchall() == [(1,)]


async def test_accept_signals_only_after_receipt_is_committed(tmp_path):
    path = tmp_path / "app.db"
    signals = []

    def invalidate(cid):
        # 独立连接只能看到已提交的回执。
        signals.append(("invalidate", cid, count(path, "request_receipts")))

    def notify(candidate):
        signals.append(("notify", candidate.serial_key, candidate.job_id))

    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database, notify=notify, invalidate=invalidate)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        cid = conversation.conversation_id
        accepted = await services.messages.accept_message(
            cid, MessageCommand(request_id="r1", content="你好"),
        )

    assert signals == [("invalidate", cid, 1), ("notify", cid, accepted.job_id)]


async def test_receipt_failure_rolls_back_without_signalling(tmp_path):
    path = tmp_path / "app.db"
    signals = []
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database, notify=signals.append, invalidate=signals.append)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(
                "CREATE TRIGGER reject_receipt BEFORE INSERT ON request_receipts "
                "BEGIN SELECT RAISE(ABORT, 'receipt rejected'); END"
            )
        with pytest.raises(IntegrityError, match="receipt rejected"):
            await services.messages.accept_message(
                conversation.conversation_id, MessageCommand(request_id="r1", content="你好"),
            )

    assert signals == []
    for table in ("windows", "turns", "messages", "reply_jobs", "request_receipts"):
        assert count(path, table) == 0, table


async def test_second_message_appends_and_obsoletes_the_previous_job(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        first = await services.messages.accept_message(
            conversation.conversation_id, MessageCommand(request_id="r1", content="一"),
        )
        second = await services.messages.accept_message(
            conversation.conversation_id, MessageCommand(request_id="r2", content="二"),
        )

    assert second.turn_id == first.turn_id
    assert (first.input_version, second.input_version) == (1, 2)
    assert count(path, "turns") == 1
    assert count(path, "messages") == 2

    with closing(sqlite3.connect(path)) as connection:
        states = [row[0] for row in connection.execute("SELECT state FROM reply_jobs ORDER BY created_at")]
        seqs = [row[0] for row in connection.execute("SELECT message_seq FROM messages ORDER BY message_seq")]
    assert states == ["obsolete", "ready"]
    assert seqs == [1, 2]


async def test_replaying_the_same_request_returns_the_same_receipt(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        first = await services.messages.accept_message(
            conversation.conversation_id, MessageCommand(request_id="r1", content="你好"),
        )
        again = await services.messages.accept_message(
            conversation.conversation_id, MessageCommand(request_id="r1", content="你好"),
        )

    assert again == first
    assert count(path, "messages") == 1
    assert count(path, "reply_jobs") == 1
    assert count(path, "request_receipts") == 1


async def test_same_request_with_different_content_is_a_conflict(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        await services.messages.accept_message(
            conversation.conversation_id, MessageCommand(request_id="r1", content="一"),
        )
        with pytest.raises(IdempotencyConflictError):
            await services.messages.accept_message(
                conversation.conversation_id, MessageCommand(request_id="r1", content="二"),
            )

    assert count(path, "messages") == 1


async def test_unknown_conversation_is_not_found(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).messages
        with pytest.raises(NotFoundError):
            await service.accept_message("missing", MessageCommand(request_id="r1", content="你好"))


async def test_character_must_match_the_conversation(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        with pytest.raises(InvalidStateError):
            await services.messages.accept_message(
                conversation.conversation_id, MessageCommand(request_id="r1", content="你好", character_id="c2"),
            )
