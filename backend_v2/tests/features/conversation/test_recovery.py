"""故障演练：进程退出、租约接管、旧库升级之后任务都还在。"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from features.conversation import (
    CONVERSATION_SCHEMA,
    ReplyJobSource,
    build_conversation_services,
)
from contracts.conversation import MessageCommand
from contracts.reply import ReplyDraft
from features.conversation.conversation_store_sqlite import SQLiteConversationStore
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite
from tests.support.reply_service import adopt_draft


async def seed(database):
    """建一条对话、发一条消息，返回（对话标识、任务标识、存储）。"""
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation("c1")).conversation
    accepted = await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
    )
    return conversation.conversation_id, accepted.job_id, SQLiteReplyJobStore(database)


async def test_restart_reclaims_jobs_left_running(tmp_path):
    # 进程被强杀：任务停在 running，租约还没到期，没人会再来完成它。
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, job_id, store = await seed(database)
        source = ReplyJobSource(store)
        claimed = await source.claim((await source.scan(10))[0])

        # 重启：拿到数据目录独占锁，确定没有别的执行者，把 running 全部收回。
        reclaimed = await store.reclaim_running_reply_jobs(datetime.now(timezone.utc))
        claimed_again = await source.claim((await source.scan(10))[0])

    assert claimed.job_id == job_id
    assert reclaimed == 1
    assert claimed_again is not None and claimed_again.job_id == job_id


async def test_taken_over_lease_blocks_the_old_executor(tmp_path):
    # 执行者 A 拿着租约消失了；租约过期后 B 接手，A 再醒过来已经没发言权。
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, job_id, store = await seed(database)
        source = ReplyJobSource(store)
        now = datetime.now(timezone.utc)

        # A 领走，租约立刻过期。
        claimed_a = await source.claim((await source.scan(10))[0])
        async with database.transaction() as session:
            await session.execute(
                text("UPDATE reply_jobs SET lease_until = :past WHERE job_id = :j"),
                {"past": (now - timedelta(seconds=1)).isoformat(), "j": job_id},
            )
        await store.reset_expired_reply_jobs(now)

        # B 接手。
        claimed_b = await source.claim((await source.scan(10))[0])
        # A 的两条路都被拒：续租失败、采用被丢弃。
        renewed = await store.renew_reply_lease(
            job_id, claimed_a.retry_count, now, now + timedelta(seconds=15),
        )
        adopted = await adopt_draft(store, claimed_a, ReplyDraft(content="A 的迟到回复"), now)

        conversation_store = SQLiteConversationStore(database)
        page = await conversation_store.list_messages(conversation_id, None, None, 10)

    assert claimed_b is not None and claimed_b.retry_count == claimed_a.retry_count + 1
    assert renewed is False
    assert adopted is None
    assert [message.role for message in page.items] == ["user"]


async def test_upgrade_keeps_a_pending_job(tmp_path):
    # 第 5 版的库里排着一条任务；升到当前版本之后它还能被领走。
    # 这条任务用原始 SQL 写进去：它属于旧版本，不该经过今天的 ORM。
    legacy = ModuleSchema(name="conversation", versions=CONVERSATION_SCHEMA.versions[:5])
    now = datetime.now(timezone.utc).isoformat()
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((legacy,))
        await _insert_pending_job(database, now)

        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))

        store = SQLiteReplyJobStore(database)
        source = ReplyJobSource(store)
        candidates = await source.scan(10)
        claimed = await source.claim(candidates[0])

    assert [candidate.job_id for candidate in candidates] == [JOB_ID]
    assert claimed is not None and claimed.job_id == JOB_ID


CONVERSATION_ID = "conversation_legacy"
JOB_ID = "job_legacy"


async def _insert_pending_job(database, now: str) -> None:
    """按第 5 版的表结构写入一条待领任务。

    Args:
        database: 已打开的业务库。
        now: 写入时间，ISO 字符串。
    """
    async with database.transaction() as session:
        await session.execute(text(
            "INSERT INTO conversations (conversation_id, character_id, created_at) "
            "VALUES (:cid, 'c1', :now)"
        ), {"cid": CONVERSATION_ID, "now": now})
        await session.execute(text(
            "INSERT INTO sessions (session_id, conversation_id, session_seq, status, created_at) "
            "VALUES ('session_legacy', :cid, 1, 'current', :now)"
        ), {"cid": CONVERSATION_ID, "now": now})
        await session.execute(text(
            "INSERT INTO turns (turn_id, session_id, turn_seq, turn_state, input_version, "
            "row_version, created_at, updated_at) "
            "VALUES ('turn_legacy', 'session_legacy', 1, 'current', 1, 0, :now, :now)"
        ), {"now": now})
        await session.execute(text(
            "INSERT INTO reply_jobs (job_id, turn_id, expected_input_version, state, priority, "
            "available_at, retry_count, created_at, updated_at) "
            "VALUES (:jid, 'turn_legacy', 1, 'ready', 0, :now, 0, :now, :now)"
        ), {"jid": JOB_ID, "now": now})


async def test_upgrade_clears_stale_frozen_input(tmp_path):
    # 第 10 版的库里，一条失败任务带着旧格式的冻结输入；升到当前版本后它要重新组装，
    # 否则手动重试一上来就读到读不懂的文本。
    legacy = ModuleSchema(name="conversation", versions=CONVERSATION_SCHEMA.versions[:10])
    now = datetime.now(timezone.utc).isoformat()
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((legacy,))
        await _insert_pending_job(database, now)
        async with database.transaction() as session:
            await session.execute(text(
                "UPDATE reply_jobs SET state = 'failed', frozen_input = 'old-format' "
                "WHERE job_id = :jid"
            ), {"jid": JOB_ID})

        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))

        async with database.db_session() as session:
            frozen = await session.scalar(text(
                "SELECT frozen_input FROM reply_jobs WHERE job_id = :jid"
            ), {"jid": JOB_ID})

    assert frozen is None
