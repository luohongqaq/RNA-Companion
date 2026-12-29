"""验证采用回复：消息、回合、任务与事件一起提交。"""

from datetime import datetime, timezone

import pytest

from sqlalchemy import text

from features.conversation import CONVERSATION_SCHEMA, ReplyJobSource, build_conversation_services
from contracts.conversation import MessageCommand
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.reply_service import adopt_draft


DRAFT = ReplyDraft(content="我在，怎么了？")


async def claim_one(database):
    """建对话、发消息、扫描并领取一条任务。

    Args:
        database: 已打开的业务库。

    Returns:
        (对话标识, 领到的任务)。
    """
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation("c1")).conversation
    await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
    )
    source = ReplyJobSource(SQLiteReplyJobStore(database))
    return conversation.conversation_id, await source.claim((await source.scan(10))[0])


async def snapshot(database, job_id):
    """读出库里四条相关记录的当前状态。

    Args:
        database: 已打开的业务库。
        job_id: 任务标识。

    Returns:
        消息、回合、任务、事件四组值。
    """
    async with database.db_session() as session:
        messages = (
            await session.execute(
                text("SELECT role, content, message_seq FROM messages ORDER BY message_seq")
            )
        ).all()
        turn = (
            await session.execute(
                text("SELECT turn_state, accepted_message_id, completed_at FROM turns")
            )
        ).one()
        job = (
            await session.execute(
                text("SELECT state, lease_until, finished_at FROM reply_jobs WHERE job_id = :job_id"),
                {"job_id": job_id},
            )
        ).one()
        events = (
            await session.execute(text("SELECT kind, message_id FROM conversation_events"))
        ).all()
    return messages, turn, job, events


async def test_adoption_writes_message_turn_job_and_event(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)

        adopted = await adopt_draft(store, claimed, DRAFT, datetime.now(timezone.utc))
        messages, turn, job, events = await snapshot(database, claimed.job_id)

    assert adopted is not None
    assert adopted.event_id is not None
    assert [row[0] for row in messages] == ["user", "character"]
    assert messages[1][1] == DRAFT.content
    assert messages[1][2] == 2
    assert turn[0] == "complete"
    assert turn[1] == adopted.message_id
    assert turn[2] is not None
    assert job[0] == "done"
    assert job[1] is None
    assert job[2] is not None
    assert [row[0] for row in events] == ["reply_completed"]
    assert events[0][1] == adopted.message_id


async def test_adoption_writes_the_visual_choice(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)
        draft = ReplyDraft(content="我在。", pose_name="正面自然站姿", expression_name="平静")

        await adopt_draft(store, claimed, draft, datetime.now(timezone.utc))
        async with database.db_session() as session:
            row = (
                await session.execute(
                    text("SELECT pose_name, expression_name FROM messages WHERE role = 'character'")
                )
            ).one()

    assert tuple(row) == ("正面自然站姿", "平静")


async def test_second_adoption_returns_the_same_message(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)
        now = datetime.now(timezone.utc)

        first = await adopt_draft(store, claimed, DRAFT, now)
        again = await adopt_draft(store, claimed, DRAFT, now)
        messages, _, _, events = await snapshot(database, claimed.job_id)

    assert again is not None
    assert again.message_id == first.message_id
    assert again.event_id is None          # 不再写第二条事件
    assert len(messages) == 2              # 也没有第二条回复
    assert len(events) == 1


async def test_adoption_is_discarded_after_the_job_is_taken_over(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)
        # 模拟租约过期后被别人重领：领取代次前进一格。
        async with database.transaction() as session:
            await session.execute(text("UPDATE reply_jobs SET retry_count = retry_count + 1"))

        adopted = await adopt_draft(store, claimed, DRAFT, datetime.now(timezone.utc))
        messages, _, _, _ = await snapshot(database, claimed.job_id)

    assert adopted is None
    assert len(messages) == 1              # 只有用户那条


async def test_adoption_is_discarded_after_new_input(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)
        service = build_conversation_services(database).messages
        # 用户又发了一条：回合的输入代次前进。
        await service.accept_message(conversation_id, MessageCommand(request_id="r2", content="算了"))

        adopted = await adopt_draft(store, claimed, DRAFT, datetime.now(timezone.utc))
        messages, _, job, events = await snapshot(database, claimed.job_id)

    assert adopted is None
    assert [row[0] for row in messages] == ["user", "user"]
    assert job[0] == "obsolete"
    assert events == []


async def test_done_job_without_accepted_message_fails_loudly(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)
        # 把任务改成 done，却不在回合上留采用的回复：模拟被外部改坏的数据。
        async with database.transaction() as session:
            await session.execute(text("UPDATE reply_jobs SET state = 'done'"))

        with pytest.raises(RuntimeError):
            await adopt_draft(store, claimed, DRAFT, datetime.now(timezone.utc))


async def test_adoption_records_the_turn_tokens(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)

        await adopt_draft(store, claimed, DRAFT, datetime.now(timezone.utc), 42)
        async with database.db_session() as session:
            stored = (
                await session.execute(text("SELECT turn_token_count FROM turns"))
            ).scalar_one()

    assert stored == 42
