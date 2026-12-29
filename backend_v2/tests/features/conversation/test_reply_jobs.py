"""验证回复任务的扫描、领取、租约与串行键。"""

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from features.conversation import CONVERSATION_SCHEMA, ReplyJobSource, build_conversation_services
from contracts.conversation import MessageCommand
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from shared.jobs import JobCandidate, Lease
from infrastructure.sqlite import SchemaMigrator, open_sqlite


async def seed(database, character="c1"):
    """建一条对话并发一条消息，返回（对话标识、任务标识）。

    Args:
        database: 已打开的业务库。
        character: 角色标识。

    Returns:
        (conversation_id, job_id)。
    """
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation(character)).conversation
    accepted = await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id=f"r-{character}", content="你好"),
    )
    return conversation.conversation_id, accepted.job_id


async def read_job(database, job_id):
    """读一条任务的当前状态。

    Args:
        database: 已打开的业务库。
        job_id: 任务标识。

    Returns:
        (state, lease_until, retry_count)。
    """
    async with database.db_session() as session:
        return (
            await session.execute(
                text("SELECT state, lease_until, retry_count FROM reply_jobs WHERE job_id = :job_id"),
                {"job_id": job_id},
            )
        ).one()


async def add_second_job(database, conversation_id, priority=0):
    """在同一个对话里插一个可以领的第二条任务。

    Args:
        database: 已打开的业务库。
        conversation_id: 所属对话。
        priority: 任务优先级。

    Returns:
        新任务标识。
    """
    moment = datetime.now(timezone.utc).isoformat()
    async with database.transaction() as session:
        window_id = (
            await session.execute(
                text("SELECT window_id FROM windows WHERE conversation_id = :cid"),
                {"cid": conversation_id},
            )
        ).scalar_one()
        next_seq = (
            await session.execute(
                text("SELECT COALESCE(MAX(turn_seq), 0) + 1 FROM turns WHERE window_id = :sid"),
                {"sid": window_id},
            )
        ).scalar_one()
        turn_id = f"{window_id}-t{next_seq}"
        await session.execute(
            text(
                "INSERT INTO turns (turn_id, window_id, turn_seq, turn_state, input_version,"
                " row_version, created_at, updated_at)"
                " VALUES (:turn_id, :window_id, :turn_seq, 'complete', 1, 1, :moment, :moment)"
            ),
            {
                "turn_id": turn_id,
                "window_id": window_id,
                "turn_seq": next_seq,
                "moment": moment,
            },
        )
        job_id = f"{turn_id}-job"
        await session.execute(
            text(
                "INSERT INTO reply_jobs (job_id, turn_id, expected_input_version, state, priority,"
                " available_at, retry_count, created_at, updated_at)"
                " VALUES (:job_id, :turn_id, 1, 'ready', :priority, :moment, 0, :moment, :moment)"
            ),
            {"job_id": job_id, "turn_id": turn_id, "priority": priority, "moment": moment},
        )
    return job_id


async def test_scan_lists_the_ready_job(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, job_id = await seed(database)
        source = ReplyJobSource(SQLiteReplyJobStore(database))

        candidates = await source.scan(10)

    assert [candidate.job_id for candidate in candidates] == [job_id]
    assert candidates[0].serial_key == conversation_id


async def test_claim_marks_running_and_returns_the_handle(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, job_id = await seed(database)
        source = ReplyJobSource(SQLiteReplyJobStore(database))
        candidates = await source.scan(10)

        claimed = await source.claim(candidates[0])
        state, lease_until, retry_count = await read_job(database, job_id)

    assert claimed.job_id == job_id
    assert claimed.conversation_id == conversation_id
    assert claimed.expected_input_version == 1
    assert claimed.retry_count == 1
    assert state == "running"
    assert lease_until is not None
    assert retry_count == 1


async def test_second_claim_returns_none(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, job_id = await seed(database)
        source = ReplyJobSource(SQLiteReplyJobStore(database))
        candidates = await source.scan(10)

        first = await source.claim(candidates[0])
        second = await source.claim(candidates[0])

    assert first is not None
    assert second is None


async def test_obsolete_job_cannot_be_claimed(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, first_job = await seed(database)
        service = build_conversation_services(database).messages
        # 同一回合追加一条输入：第一条任务作废，新任务可领。
        second = await service.accept_message(
            conversation_id, MessageCommand(request_id="r2", content="再补一句"),
        )
        source = ReplyJobSource(SQLiteReplyJobStore(database))

        candidates = await source.scan(10)
        claimed_old = await source.claim(
            JobCandidate(job_id=first_job, serial_key=conversation_id)
        )

    assert [candidate.job_id for candidate in candidates] == [second.job_id]
    assert claimed_old is None


async def test_future_job_is_not_ready(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, job_id = await seed(database)
        async with database.transaction() as session:
            await session.execute(
                text("UPDATE reply_jobs SET available_at = :later WHERE job_id = :job_id"),
                {
                    "later": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                    "job_id": job_id,
                },
            )
        source = ReplyJobSource(SQLiteReplyJobStore(database))

        candidates = await source.scan(10)
        # 扫描不到它，但要确认直接领也领不动：过滤条件在 UPDATE 里也有一份。
        claimed = await source.claim(
            JobCandidate(job_id=job_id, serial_key=conversation_id)
        )

    assert candidates == []
    assert claimed is None


async def test_expired_lease_is_reset_and_claimable_again(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, job_id = await seed(database)
        store = SQLiteReplyJobStore(database)
        source = ReplyJobSource(store)
        candidates = await source.scan(10)

        now = datetime.now(timezone.utc)
        # 领走，但租约当场就过期：模拟执行者拿到任务后消失。
        await store.claim_reply_job(job_id, now, now - timedelta(seconds=1))
        reset = await store.reset_expired_reply_jobs(now)
        candidates_again = await source.scan(10)
        claimed = await source.claim(candidates_again[0])

    assert reset == 1
    assert [candidate.job_id for candidate in candidates_again] == [job_id]
    assert claimed.job_id == job_id


async def test_same_conversation_cannot_run_two_jobs(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, first_job = await seed(database)
        second_job = await add_second_job(database, conversation_id)
        source = ReplyJobSource(SQLiteReplyJobStore(database))
        candidates = await source.scan(10)

        claimed_first = await source.claim(candidates[0])
        claimed_second = await source.claim(candidates[1])

    assert {candidate.job_id for candidate in candidates} == {first_job, second_job}
    assert claimed_first is not None
    assert claimed_second is None


async def test_concurrent_claims_only_one_wins(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, job_id = await seed(database)
        source = ReplyJobSource(SQLiteReplyJobStore(database))
        candidates = await source.scan(10)

        results = await asyncio.gather(
            source.claim(candidates[0]), source.claim(candidates[0]),
        )

    assert sum(1 for result in results if result is not None) == 1


async def test_scan_reclaims_expired_lease_without_restart(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, job_id = await seed(database)
        store = SQLiteReplyJobStore(database)
        source = ReplyJobSource(store)
        candidates = await source.scan(10)

        now = datetime.now(timezone.utc)
        # 领走，租约当场过期：模拟执行者崩了，进程也没重启。
        await store.claim_reply_job(job_id, now, now - timedelta(seconds=1))
        reclaimed = await source.scan(10)

    assert [candidate.job_id for candidate in candidates] == [job_id]
    # 没有重启、没有显式重置，扫描自己把过期租约收回来了。
    assert [candidate.job_id for candidate in reclaimed] == [job_id]


async def test_renew_extends_the_lease(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, job_id = await seed(database)
        store = SQLiteReplyJobStore(database)
        source = ReplyJobSource(store)
        claimed = await source.claim((await source.scan(10))[0])

        now = datetime.now(timezone.utc)
        renewed = await store.renew_reply_lease(
            job_id, claimed.retry_count, now, Lease(60.0).deadline(now),
        )
        _, lease_until, retry_count = await read_job(database, job_id)

    assert renewed is True
    assert lease_until is not None
    assert retry_count == 1


async def test_renew_fails_after_the_job_is_taken_over(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, job_id = await seed(database)
        store = SQLiteReplyJobStore(database)
        source = ReplyJobSource(store)
        first = await source.claim((await source.scan(10))[0])

        # 让租约过期并被收回，然后由别人重新领取：代次前进一格。
        now = datetime.now(timezone.utc)
        async with database.transaction() as session:
            await session.execute(
                text("UPDATE reply_jobs SET lease_until = :past WHERE job_id = :job_id"),
                {"past": (now - timedelta(seconds=1)).isoformat(), "job_id": job_id},
            )
        await source.scan(10)
        second = await source.claim((await source.scan(10))[0])

        # 老执行者拿着上一代来续租，必须失败。
        renewed = await store.renew_reply_lease(
            job_id, first.retry_count, now, Lease(60.0).deadline(now),
        )

    assert second.retry_count == 2
    assert renewed is False
