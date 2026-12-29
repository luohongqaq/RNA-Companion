"""摘要任务的存储：登记、领取、发布、失败和来源读取。"""

import pytest
from sqlalchemy import text

from contracts.context_compaction import CompactionState
from features.context_compaction.domain.summary import GeneratedSummary
from features.context_compaction.input_processor import CompactionInputProcessor
from features.context_compaction.domain.policy import HandoffPolicy
from features.context_compaction import ContextCompactionService, migrate as migrate_compaction
from features.context_compaction.compaction_store_sqlite import SQLiteCompactionStore
from features.context_compaction.store.orm_models import CompactionJobRow
from features.conversation import ReplyJobSource, build_conversation_services, migrate as migrate_conversation
from contracts.conversation import MessageCommand
from features.context_compaction.compaction_processing import CompactionJobExecutor, CompactionJobSource
from features.conversation.conversation_store_sqlite import SQLiteConversationStore
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from infrastructure.sqlite import open_sqlite
from shared.errors import PermanentFailure, TemporaryFailure
from shared.jobs import JobFailure
from shared.time import BackendTime
from tests.support.reply_inputs import CountingCounter
from tests.support.reply_service import adopt_draft


async def migrate(database) -> None:
    """按实际装配顺序建好对话和压缩表。"""
    await migrate_conversation(database)
    await migrate_compaction(database)


def compaction_service(store: SQLiteCompactionStore) -> ContextCompactionService:
    """装配只做读取的摘要服务，生成能力由测试执行器传入。"""
    return ContextCompactionService(None, None, CountingCounter(), HandoffPolicy(), store=store)


async def current_window_id(database) -> str:
    """取当前窗口的标识。

    Args:
        database: 已打开的业务库。

    Returns:
        当前窗口标识。
    """
    async with database.db_session() as session:
        return (
            await session.execute(text("SELECT window_id FROM windows WHERE status = 'current'"))
        ).scalar_one()


async def adopt_one(database, conversation_id: str, request_id: str) -> None:
    """收一条消息并采用一条回复。

    Args:
        database: 已打开的业务库。
        conversation_id: 对话标识。
        request_id: 这条消息的请求标识。
    """
    service = build_conversation_services(database).messages
    await service.accept_message(conversation_id, MessageCommand(request_id=request_id, content="在吗"))
    store = SQLiteReplyJobStore(database)
    source = ReplyJobSource(store)
    claimed = await source.claim((await source.scan(10))[0])
    await adopt_draft(store, claimed, ReplyDraft(content="我在。"), BackendTime.now(), 42)


async def registered(
    database, turns: int = 1, through: int | None = None,
) -> tuple[SQLiteCompactionStore, str, str]:
    """建一条对话、走够轮次，再登记一条摘要任务。

    Args:
        database: 已打开的业务库。
        turns: 先在窗口里走几轮。
        through: 冻结点；默认冻结全部轮次。

    Returns:
        任务仓储、快照仓储、窗口标识和任务标识。
    """
    service = build_conversation_services(database).conversations
    conversation = (await service.open_conversation("c1")).conversation
    for index in range(turns):
        await adopt_one(database, conversation.conversation_id, f"r{index}")
    store = SQLiteCompactionStore(database)
    window_id = await current_window_id(database)
    job_id = await store.register_compaction_job(
        window_id, turns if through is None else through,
    )
    assert job_id is not None
    return store, window_id, job_id


async def make_available(database, job_id: str) -> None:
    """把任务的可领取时间挪到现在，模拟重试时间已到。

    Args:
        database: 已打开的业务库。
        job_id: 任务标识。
    """
    async with database.transaction() as session:
        await session.execute(
            text("UPDATE context_jobs SET available_at = created_at WHERE job_id = :job"),
            {"job": job_id},
        )


async def retry_wait(database, job_id: str) -> float:
    """读任务这次失败之后隔了多久才放回待领。

    Args:
        database: 已打开的业务库。
        job_id: 任务标识。

    Returns:
        可领取时间与失败时间的差，单位为秒。
    """
    async with database.db_session() as session:
        job = await session.get(CompactionJobRow, job_id)
        assert job is not None
        return (job.available_at - job.updated_at).total_seconds()


async def test_one_live_job_per_window(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, window_id, job_id = await registered(database)

        assert job_id
        assert await store.register_compaction_job(window_id, 3) is None


async def test_executor_passes_only_frozen_turns_to_compaction(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, window_id, _ = await registered(database, turns=2, through=1)
        services = build_conversation_services(database)
        source = CompactionJobSource(
            services.context.read_window_conversation_ids,
            store.scan_compaction_jobs,
            store.claim_compaction_job,
        )
        conversation = (await services.conversations.open_conversation("c1")).conversation
        job = await source.claim((await source.scan(10))[0])
        assert job is not None

        async def compact(source):
            assert source.conversation_id == conversation.conversation_id
            assert source.inherited is None
            assert [turn.turn_seq for turn in source.turns] == [1]
            assert CompactionInputProcessor.source_ref(source.turns[0])["turn_id"] == source.turns[0].turn_id
            return GeneratedSummary("摘要", {"summary": "摘要"}, "hash")

        await CompactionJobExecutor(
            services.context.read_window_source, compact,
            store.publish_summary, store.fail_compaction_job,
            store.renew_compaction_lease,
        ).execute(job)

        snapshot = await store.read_summary_snapshot(window_id)
        assert snapshot is not None
        assert (snapshot.summary_text, snapshot.through_turn_seq) == ("摘要", 1)


async def test_scan_hands_out_the_conversation_and_claim_takes_it_once(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, window_id, job_id = await registered(database)

        services = build_conversation_services(database)
        source = CompactionJobSource(
            services.context.read_window_conversation_ids,
            store.scan_compaction_jobs,
            store.claim_compaction_job,
        )
        candidates = await source.scan(10)
        assert [item.job_id for item in candidates] == [job_id]
        conversation = (await services.conversations.open_conversation("c1")).conversation
        assert candidates[0].serial_key == conversation.conversation_id

        claimed = await store.claim_compaction_job(job_id)
        assert claimed is not None
        assert (claimed.window_id, claimed.through_turn_seq, claimed.retry_count) == (
            window_id, 1, 1,
        )
        assert await store.claim_compaction_job(job_id) is None


async def test_an_expired_lease_goes_back_to_the_queue(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, _, job_id = await registered(database)

        await store.claim_compaction_job(job_id)
        # 租约过期：把到期时间挪到过去，回收时它才回到待领。
        async with database.transaction() as session:
            await session.execute(
                text("UPDATE context_jobs SET lease_until = '2000-01-01T00:00:00+00:00'"
                     " WHERE job_id = :job"),
                {"job": job_id},
            )
        # 派发器每次扫描前自己回收过期租约，任务回到待领。
        services = build_conversation_services(database)
        source = CompactionJobSource(
            services.context.read_window_conversation_ids,
            store.scan_compaction_jobs,
            store.claim_compaction_job,
            store.reset_expired_compaction_jobs,
        )
        assert [item.job_id for item in await source.scan(10)] == [job_id]


async def test_publishing_writes_one_snapshot_and_finishes_the_job(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, window_id, job_id = await registered(database)
        claimed = await store.claim_compaction_job(job_id)
        assert claimed is not None

        assert await store.publish_summary(job_id, 1, GeneratedSummary("摘要", {"summary": "摘要"}, "hash")) is True
        snapshot = await store.read_summary_snapshot(window_id)
        assert snapshot is not None
        assert (snapshot.summary_text, snapshot.content_hash) == ("摘要", "hash")
        assert snapshot.summary_json == {"summary": "摘要"}
        assert (snapshot.from_turn_seq, snapshot.through_turn_seq) == (1, 1)

        # 同一代次的重复发布只认第一次；被接管后旧结果不能再写。
        assert await store.publish_summary(job_id, 1, GeneratedSummary("另一份", {"summary": "另一份"}, "hash2")) is False


async def test_compaction_migration_reuses_legacy_tables(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, window_id, job_id = await registered(database)
        claim = await store.claim_compaction_job(job_id)
        assert claim is not None
        assert await store.publish_summary(job_id, claim.retry_count, GeneratedSummary("旧摘要", {}, "hash"))
        before = await store.read_summary_snapshot(window_id)
        assert before is not None

        # 模拟尚未有独立压缩台账的旧库，快照表也还没有结构化摘要列。
        async with database.transaction() as session:
            await session.execute(text("DELETE FROM schema_versions WHERE module = 'context_compaction'"))
            await session.execute(text("ALTER TABLE context_jobs RENAME COLUMN window_id TO session_id"))
            await session.execute(text("ALTER TABLE context_snapshots RENAME COLUMN window_id TO session_id"))
            await session.execute(text("ALTER TABLE context_snapshots DROP COLUMN summary_json"))
        await migrate_compaction(database)
        await migrate_compaction(database)

        assert await store.read_summary_snapshot(window_id) == before
        assert await store.register_compaction_job(window_id, 1) is None
        async with database.db_session() as session:
            module_version = await session.scalar(text(
                "SELECT version FROM schema_versions WHERE module = 'context_compaction'"
            ))
            assert module_version == 3
            assert await session.scalar(text("SELECT seal_request_id FROM context_jobs")) is None


async def test_failure_stops_after_eight_retries(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, _, job_id = await registered(database)

        results = []
        waits = []
        for _ in range(8):
            await make_available(database, job_id)
            claimed = await store.claim_compaction_job(job_id)
            assert claimed is not None
            results.append(
                await store.fail_compaction_job(job_id, claimed.retry_count, JobFailure.from_exception(TemporaryFailure("x")))
            )
            waits.append(await retry_wait(database, job_id))

        # 八次退避后仍失败，任务结束，但原始异常仍是暂时失败。
        assert results == [True] * 8
        assert waits == [2, 5, 15, 60, 300, 900, 3600, 10800]
        await make_available(database, job_id)
        last = await store.claim_compaction_job(job_id)
        failure = JobFailure.from_exception(TemporaryFailure("限流"), attempt=last.retry_count)
        assert not await store.fail_compaction_job(job_id, last.retry_count, failure)
        async with database.db_session() as session:
            row = await session.get(CompactionJobRow, job_id)
            assert (row.state, row.failure_count) == ("failed", 9)
            assert row.lease_until is None and row.finished_at is not None
            assert not JobFailure.from_json(row.failure_json).is_permanent
        assert await store.scan_compaction_jobs(10) == []


async def test_a_permanent_failure_stops_the_job(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, _, job_id = await registered(database)

        claimed = await store.claim_compaction_job(job_id)
        assert claimed is not None
        assert await store.fail_compaction_job(
            job_id, claimed.retry_count, JobFailure.from_exception(PermanentFailure("x")),
        ) is False
        assert await store.scan_compaction_jobs(10) == []


async def test_a_restart_returns_interrupted_jobs_to_the_queue(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, _, job_id = await registered(database)

        claimed = await store.claim_compaction_job(job_id)
        assert claimed is not None
        await store.fail_compaction_job(job_id, claimed.retry_count, JobFailure.from_exception(TemporaryFailure("x")))
        await make_available(database, job_id)
        assert await store.claim_compaction_job(job_id) is not None

        # 进程在执行到一半时停下：启动收回后立刻可领，已累计的失败次数保留。
        assert await store.reset_interrupted_compaction_jobs() == 1
        async with database.db_session() as session:
            job = await session.get(CompactionJobRow, job_id)
            assert job is not None
            assert (job.state, job.failure_count) == ("ready", 1)
        assert [item.job_id for item in await store.scan_compaction_jobs(10)] == [job_id]
        # 待领的任务不是被打断的，第二次启动收回不再动它。
        assert await store.reset_interrupted_compaction_jobs() == 0


async def test_the_executor_retries_on_unclassified_failure(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, window_id, job_id = await registered(database)
        service = build_conversation_services(database).context

        async def compact(*_args):
            raise RuntimeError("模型超时")

        job = await store.claim_compaction_job(job_id)
        assert job is not None
        executor = CompactionJobExecutor(
            service.read_window_source, compact,
            store.publish_summary, store.fail_compaction_job,
            store.renew_compaction_lease,
        )
        with pytest.raises(RuntimeError):
            await executor.execute(job)

        assert await store.read_compaction_state(window_id) == CompactionState(1, "pending")


async def test_the_source_is_complete_turns_in_order(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        _, window_id, _ = await registered(database, turns=2)

        service = build_conversation_services(database).context
        result = await service.read_window_source(window_id, 2)
        turns = result.turns
        assert [turn.turn_seq for turn in turns] == [1, 2]
        assert [message.role for message in turns[0].user_messages] == ["user"]
        assert turns[0].accepted_reply.role == "character"
        assert turns[0].user_messages[0].local_date is not None

        assert len((await service.read_window_source(window_id, 1)).turns) == 1


async def test_the_store_returns_its_own_window_source(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        _, window_id, _ = await registered(database, turns=2)

        source = await SQLiteConversationStore(database).read_window_source(window_id, 2)

        assert source.conversation_id
        assert [turn.turn_seq for turn in source.turns] == [1, 2]
        assert source.inherited is None


async def test_no_snapshot_before_a_summary_is_published(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, window_id, _ = await registered(database)

        assert await store.read_summary_snapshot(window_id) is None


async def sealed_successor(database, predecessor: str, covered: int) -> str:
    """把一个窗口标成封存，再建一个指向它的窗口。

    Args:
        database: 已打开的业务库。
        predecessor: 前驱窗口。
        covered: 摘要覆盖到的轮次。

    Returns:
        新窗口标识。
    """
    async with database.transaction() as session:
        await session.execute(
            text("UPDATE context_snapshots SET state = 'adopted', adopted_at = created_at"
                 " WHERE window_id = :window AND through_turn_seq = :through"),
            {"window": predecessor, "through": covered},
        )
        await session.execute(
            text("UPDATE windows SET status = 'sealed', sealed_at = created_at"
                 " WHERE window_id = :window"),
            {"window": predecessor},
        )
        await session.execute(
            text(
                "INSERT INTO windows (window_id, conversation_id, window_seq, status, created_at,"
                " predecessor_window_id) SELECT 'window-2', conversation_id, window_seq + 1,"
                " 'current', created_at, window_id FROM windows WHERE window_id = :window"
            ),
            {"window": predecessor},
        )
    return "window-2"


async def test_inherited_context_carries_the_sealed_summary_and_tail(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store, window_id, job_id = await registered(database, turns=2, through=1)
        await store.claim_compaction_job(job_id)
        await store.publish_summary(job_id, 1, GeneratedSummary("摘要", {"summary": "摘要"}, "hash"))
        successor = await sealed_successor(database, window_id, covered=1)

        source = await build_conversation_services(database).context.read_window_source(successor, 1)
        inherited = await compaction_service(store)._input_processor._build_inherited_context(source.inherited)
        assert inherited["ref"]["predecessor_window_id"] == window_id
        assert inherited["snapshot"]["structured_summary"] == {"summary": "摘要"}
        # 摘要只覆盖第 1 轮，第 2 轮作为尾部原文带过来。
        assert [turn["turn_seq"] for turn in inherited["complete_turns"]] == [2]
