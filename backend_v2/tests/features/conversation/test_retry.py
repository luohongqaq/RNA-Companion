"""验证失败重试：退避、上限，以及手动重试的幂等。"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from features.conversation import (
    CONVERSATION_SCHEMA,
    build_conversation_services,
)
from contracts.conversation import MessageCommand
from features.conversation.conversation_store_sqlite import SQLiteConversationStore
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from shared.errors import PermanentFailure, TemporaryFailure
from shared.time import BackendTime
from shared.jobs import JobFailure
from features.conversation.domain.reply_job import MAX_ATTEMPTS, REPLY_RETRY
from infrastructure.sqlite import SchemaMigrator, open_sqlite


async def seed(database):
    """建一条对话并发一条消息。"""
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation("c1")).conversation
    await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
    )
    return conversation.conversation_id


async def job_id_of(database, conversation_id):
    """读出当前回合那条任务的标识与状态。"""
    async with database.db_session() as session:
        return (
            await session.execute(
                text(
                    "SELECT job_id, state, retry_count FROM reply_jobs"
                    " WHERE turn_id = (SELECT t.turn_id FROM turns t"
                    "   JOIN windows s ON s.window_id = t.window_id"
                    "   WHERE s.conversation_id = :cid AND t.turn_state = 'current')"
                ),
                {"cid": conversation_id},
            )
        ).one()


async def force_running(database, job_id, retry_count):
    """把任务摆回"第 retry_count 次领取、正在跑"的样子。"""
    async with database.transaction() as session:
        await session.execute(
            text("UPDATE reply_jobs SET state = 'running', retry_count = :n WHERE job_id = :j"),
            {"n": retry_count, "j": job_id},
        )


async def force_failed(database, job_id, attempts):
    """把任务摆成"已经失败到上限"的样子。"""
    async with database.transaction() as session:
        await session.execute(
            text(
                "UPDATE reply_jobs SET state = 'failed', retry_count = :n,"
                " failure_count = :n WHERE job_id = :j"
            ),
            {"n": attempts, "j": job_id},
        )


def test_reply_retry_intervals():
    assert REPLY_RETRY.delays == (2, 4)
    assert not REPLY_RETRY.should_retry(3)


async def test_failures_until_the_limit_then_terminal(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id = await seed(database)
        store = SQLiteReplyJobStore(database)
        job_id, _, _ = await job_id_of(database, conversation_id)

        # 每次失败前把它摆回"第 n 次领取、正在跑"的样子。
        await force_running(database, job_id, 1)
        first = await store.fail_reply_job(job_id, 1, JobFailure.from_exception(TemporaryFailure("E")), datetime.now(timezone.utc))
        await force_running(database, job_id, 2)
        second = await store.fail_reply_job(job_id, 2, JobFailure.from_exception(TemporaryFailure("E")), datetime.now(timezone.utc))
        await force_running(database, job_id, 3)
        third = await store.fail_reply_job(job_id, 3, JobFailure.from_exception(TemporaryFailure("E")), datetime.now(timezone.utc))

        # 前两次排进重试，第三次到上限转终态并写事件。
        assert (first.retrying, second.retrying, third.retrying) == (True, True, False)
        assert third.event is not None and third.event.kind == "reply_failed"

        conversation_store = SQLiteConversationStore(database)
        events = await conversation_store.list_events(conversation_id, 0, 10)
        assert [item.kind for item in events] == ["reply_failed"]
        assert MAX_ATTEMPTS == 3


async def test_manual_retry_puts_the_failed_job_back(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id = await seed(database)
        store = SQLiteReplyJobStore(database)
        job_id, _, _ = await job_id_of(database, conversation_id)
        await force_failed(database, job_id, MAX_ATTEMPTS)

        retried = await store.retry_reply(conversation_id, datetime.now(timezone.utc))
        state, retry_count = await current_state(database, job_id)

        # 幂等：再点一次没有可重试的任务。
        assert await store.retry_reply(conversation_id, datetime.now(timezone.utc)) is None

    assert retried == job_id
    assert state == "ready"
    # 手动重试不复用旧执行器的领取代次。
    assert retry_count == MAX_ATTEMPTS


async def test_manual_retry_skips_stale_failed_job(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id = await seed(database)
        service = build_conversation_services(database).messages
        store = SQLiteReplyJobStore(database)
        stale_job_id = await job_with_version(database, conversation_id, 1)
        await force_failed(database, stale_job_id, MAX_ATTEMPTS)

        # 失败后用户又追加一条输入：回合上留下旧版本的失败任务，新任务也失败了。
        await service.accept_message(
            conversation_id, MessageCommand(request_id="r2", content="再说一句"),
        )
        current_job_id = await job_with_version(database, conversation_id, 2)
        await force_failed(database, current_job_id, MAX_ATTEMPTS)

        retried = await store.retry_reply(conversation_id, datetime.now(timezone.utc))

    # 放回的是当前输入版本那条；旧那条留在 failed，不会被领走空转。
    assert retried == current_job_id
    async with open_sqlite(tmp_path / "app.db") as database:
        assert await current_state(database, stale_job_id) == ("failed", MAX_ATTEMPTS)
        assert await current_state(database, current_job_id) == ("ready", MAX_ATTEMPTS)


async def job_with_version(database, conversation_id, input_version):
    """读出当前回合里对应该输入版本的那条任务。"""
    async with database.db_session() as session:
        return (
            await session.execute(
                text(
                    "SELECT job_id FROM reply_jobs"
                    " WHERE expected_input_version = :v"
                    "   AND turn_id = (SELECT t.turn_id FROM turns t"
                    "   JOIN windows s ON s.window_id = t.window_id"
                    "   WHERE s.conversation_id = :cid AND t.turn_state = 'current')"
                ),
                {"v": input_version, "cid": conversation_id},
            )
        ).scalar_one()


async def current_state(database, job_id):
    """读出任务状态和代次。"""
    async with database.db_session() as session:
        return (
            await session.execute(
                text("SELECT state, retry_count FROM reply_jobs WHERE job_id = :j"),
                {"j": job_id},
            )
        ).one()


async def test_manual_retry_rejects_late_worker_and_refreshes_budget(tmp_path):
    """先让旧租约过期，再重开失败任务，验证旧执行器不能续租或写入终态。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id = await seed(database)
        store = SQLiteReplyJobStore(database)
        job_id, _, _ = await job_id_of(database, conversation_id)
        now = BackendTime.now()
        lease = timedelta(seconds=10)
        first = await store.claim_reply_job(job_id, now, now + lease)
        now += lease
        assert await store.reset_expired_reply_jobs(now) == 1
        second = await store.claim_reply_job(job_id, now, now + lease)
        permanent = JobFailure.from_exception(PermanentFailure("不可重试"))
        failed = await store.fail_reply_job(job_id, second.retry_count, permanent, now)
        assert failed.event is not None

        assert await store.retry_reply(conversation_id, now) == job_id
        current = await store.claim_reply_job(job_id, now, now + lease)
        assert (first.retry_count, second.retry_count, current.retry_count) == (1, 2, 3)
        assert not await store.renew_reply_lease(job_id, first.retry_count, now, now + 2 * lease)
        late = await store.fail_reply_job(job_id, first.retry_count, permanent, now)
        assert late.event is None
        assert await current_state(database, job_id) == ("running", current.retry_count)

        # 新执行器的首次暂时失败应从 1 开始计数。
        failure = JobFailure.from_exception(TemporaryFailure("暂时失败"))
        assert (await store.fail_reply_job(job_id, current.retry_count, failure, now)).retrying
        async with database.db_session() as session:
            count = await session.scalar(
                text("SELECT failure_count FROM reply_jobs WHERE job_id = :id"), {"id": job_id},
            )
        assert count == 1
        assert (await store.read_reply_status(conversation_id, now)).state == "retrying"
        assert (await store.read_reply_status(conversation_id, now + lease)).state == "ready"


@pytest.mark.parametrize("cancelled", [True, False])
async def test_reopen_adopt_stage(tmp_path, cancelled):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id = await seed(database)
        store = SQLiteReplyJobStore(database)
        job_id, _, _ = await job_id_of(database, conversation_id)
        now = BackendTime.now()
        lease = timedelta(seconds=10)
        first = await store.claim_reply_job(job_id, now, now + lease)
        async with database.transaction() as session:
            await session.execute(text(
                "UPDATE reply_jobs SET stage='adopt', raw_output='old', frozen_input='prompt'"
            ))
        assert (await store.read_reply_status(conversation_id, now)).state == "running"
        if cancelled:
            await store.cancel_reply(conversation_id, now)
        else:
            failure = JobFailure.from_exception(PermanentFailure("内部错误"))
            await store.fail_reply_job(job_id, first.retry_count, failure, now)
            assert (await store.read_reply_status(conversation_id, now)).state == "failed"
        assert await store.retry_reply(conversation_id, now) == job_id
        current = await store.claim_reply_job(job_id, now, now + lease)
        assert current.retry_count > first.retry_count
        assert not await store.renew_reply_lease(job_id, first.retry_count, now, now + 2 * lease)
        async with database.db_session() as session:
            row = (await session.execute(text("SELECT stage, raw_output, frozen_input FROM reply_jobs"))).one()
        assert row == (("generate", None, "prompt") if cancelled else ("adopt", "old", "prompt"))
