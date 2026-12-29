"""手动封存：等整窗摘要、完成后换窗、取消后原样继续。"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import text

from features.context_compaction.domain.summary import GeneratedSummary
from features.context_compaction.domain.policy import HandoffPolicy
from features.context_compaction import ContextCompactionService
from features.context_compaction import migrate as migrate_compaction
from features.context_compaction.compaction_store_sqlite import SQLiteCompactionStore
from features.conversation import (
    ConversationSealed,
    HandoffService,
    NothingToSeal,
    ReplyJobSource,
    SealInProgress,
    TurnInProgress,
    build_conversation_services,
    build_conversation_runtime,
    migrate as migrate_conversation,
)
from contracts.conversation import CancelSealResult, MessageCommand, SealRequest, SealState, SealTarget
from features.conversation.conversation_store_sqlite import SQLiteConversationStore
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from infrastructure.sqlite import open_sqlite
from shared.time import BackendTime
from shared.errors import PermanentFailure, TemporaryFailure
from shared.jobs import JobFailure
from features.context_compaction.compaction_processing import CompactionJobExecutor
from tests.features.conversation.test_compaction_jobs import make_available, retry_wait
from tests.support.reply_inputs import CountingCounter
from tests.support.reply_service import adopt_draft


SUMMARY = GeneratedSummary("整窗摘要", {"summary": "整窗摘要"}, "hash")


@pytest.mark.parametrize("error, delays", [
    (TemporaryFailure("限流"), (2, 5, 15)),
    (PermanentFailure("认证失败"), ()),
])
async def test_manual_failure_releases_input(tmp_path, error, delays):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, _ = build_compaction(database)
        handoff = build_handoff_service(database)
        job_id = await store.register_compaction_job(window_id, 2)
        await handoff.request_seal(conversation_id, "manual", SealTarget.WINDOW)
        executor = CompactionJobExecutor(
            build_conversation_services(database).context.read_window_source, AsyncMock(side_effect=error),
            store.publish_summary, store.fail_compaction_job, store.renew_compaction_lease,
            on_manual_failure=handoff.handle_manual_failure,
        )
        for delay in (*delays, None):
            claimed = await store.claim_compaction_job(job_id)
            assert claimed.seal_request_id == "manual"
            with pytest.raises(type(error)):
                await executor.execute(claimed)
            if delay is not None:
                assert await retry_wait(database, job_id) == delay
                await handoff.resume_pending_seals()
                assert (await handoff.read_seal(conversation_id)).state == SealState.PENDING
                await make_available(database, job_id)
        assert (await handoff.read_seal(conversation_id)).state == SealState.CANCELLED
        assert await store.scan_compaction_jobs(10) == []
        await adopt_one(database, conversation_id, "after-failure")


async def test_upgrade_pending_manual_job_and_resume_published_seal(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, _ = build_compaction(database)
        handoff = build_handoff_service(database)
        await handoff.request_seal(conversation_id, "upgrade", SealTarget.WINDOW)
        async with database.transaction() as session:
            await session.execute(text("ALTER TABLE context_jobs DROP COLUMN seal_request_id"))
            await session.execute(text("UPDATE schema_versions SET version=2 WHERE module='context_compaction'"))
        await migrate_compaction(database)
        await handoff.resume_pending_seals()
        job = await store.claim_compaction_job((await store.scan_compaction_jobs(10))[0].job_id)
        assert job.seal_request_id == "upgrade"
        assert await store.publish_summary(job.job_id, job.retry_count, SUMMARY)
        await handoff.resume_pending_seals()
        assert (await handoff.read_seal(conversation_id)).state == SealState.DONE
        assert await current_window_id(database) != window_id


async def test_reconcile_manual_failure_and_ignore_old_notification(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, _ = build_compaction(database)
        handoff = build_handoff_service(database)
        await handoff.request_seal(conversation_id, "first", SealTarget.WINDOW)
        job_id = (await store.scan_compaction_jobs(10))[0].job_id
        claimed = await store.claim_compaction_job(job_id)
        failure = JobFailure.from_exception(PermanentFailure("认证失败"))
        assert await store.fail_compaction_job(job_id, claimed.retry_count, failure) is False
        # 模拟终态已提交但尚未通知时退出。
        await handoff.resume_pending_seals()
        assert (await handoff.read_seal(conversation_id)).state == SealState.CANCELLED
        await handoff.request_seal(conversation_id, "second", SealTarget.WINDOW)
        await handoff.handle_manual_failure("first")
        assert await store.cancel_compaction_jobs(window_id, "first") == 0
        assert (await handoff.read_seal(conversation_id)).state == SealState.PENDING
        assert (await store.claim_compaction_job(job_id)).seal_request_id == "second"
        assert await store.fail_compaction_job(job_id, claimed.retry_count, failure) is None


async def migrate(database) -> None:
    """按实际装配顺序建好对话和压缩表。"""
    await migrate_conversation(database)
    await migrate_compaction(database)


async def adopt_one(database, conversation_id: str, request_id: str, tokens: int = 10) -> None:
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


async def current_window_id(database) -> str:
    """取当前窗口的标识。"""
    async with database.db_session() as session:
        return (
            await session.execute(text("SELECT window_id FROM windows WHERE status = 'current'"))
        ).scalar_one()


def build_compaction(database) -> tuple[SQLiteCompactionStore, ContextCompactionService]:
    """装配只读快照、不生成摘要的压缩服务。"""
    store = SQLiteCompactionStore(database)
    service = ContextCompactionService(None, None, CountingCounter(), HandoffPolicy(), store=store)
    return store, service


def build_handoff_service(database) -> HandoffService:
    """装配真实仓储和压缩服务的交接服务。"""
    _, compaction = build_compaction(database)
    return HandoffService(SQLiteConversationStore(database), compaction)


async def conversation_with_turns(database, turns: int = 2) -> tuple[str, str]:
    """建一条对话、走够轮次，返回对话标识和当前窗口标识。"""
    service = build_conversation_services(database).conversations
    conversation = (await service.open_conversation("c1")).conversation
    conversation_id = conversation.conversation_id
    for index in range(turns):
        await adopt_one(database, conversation_id, f"r{index}")
    return conversation_id, await current_window_id(database)


@pytest.mark.parametrize("target", [SealTarget.WINDOW, SealTarget.CONVERSATION])
async def test_poll_completes_seal_after_lost_notification(tmp_path, target):
    """摘要发布后不通知，运行时轮询完成封存，旧请求重复补查不会再切一次。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, compaction = build_compaction(database)
        services, runtime = build_conversation_runtime(database)
        completed = asyncio.Event()
        notify = Mock(side_effect=completed.set)
        handoff = runtime.build_handoff_service(compaction, notify_sealed=notify)
        request = await handoff.request_seal(conversation_id, "lost", target)
        candidate, = await store.scan_compaction_jobs(10)
        job = await store.claim_compaction_job(candidate.job_id)
        assert await store.publish_summary(job.job_id, job.retry_count, SUMMARY)

        async with runtime.build_seal_polling_worker(handoff, polling_interval=0.01):
            await asyncio.wait_for(completed.wait(), timeout=5)
        await handoff.check_pending_seal(request)
        notify.assert_called_once_with()
        assert (await handoff.read_seal(conversation_id)).state == SealState.DONE
        event, = await services.window_events.list_pending_events(10)
        assert event.event_id == window_id


async def test_poll_releases_only_the_matching_failed_seal(tmp_path):
    """短摘要不掩盖整窗失败，旧失败也不能取消尚在登记的新请求。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, _ = build_compaction(database)
        handoff = build_handoff_service(database)
        partial = await store.register_compaction_job(window_id, 1)
        job = await store.claim_compaction_job(partial)
        assert await store.publish_summary(partial, job.retry_count, SUMMARY)
        request = await handoff.request_seal(conversation_id, "first", SealTarget.WINDOW)
        candidate, = await store.scan_compaction_jobs(10)
        job = await store.claim_compaction_job(candidate.job_id)
        await handoff.check_pending_seal(request)
        assert (await handoff.read_seal(conversation_id)).state == SealState.PENDING
        failure = JobFailure.from_exception(PermanentFailure("认证失败"))
        assert await store.fail_compaction_job(job.job_id, job.retry_count, failure) is False
        await handoff.check_pending_seal(request)
        assert (await handoff.read_seal(conversation_id)).state == SealState.CANCELLED

        # 模拟 Conversation 已登记封存、Compaction 尚未登记摘要的间隙。
        second, created = await SQLiteConversationStore(database).begin_seal(
            conversation_id, "second", SealTarget.WINDOW,
        )
        assert created
        await handoff.check_pending_seal(second)
        await handoff.check_pending_seal(request)
        assert (await handoff.read_seal(conversation_id)).state == SealState.PENDING


async def test_poll_survives_scan_and_individual_errors(tmp_path, monkeypatch):
    """扫描异常下轮再查，单条异常不影响同轮其他请求。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        _, runtime = build_conversation_runtime(database)
        first, second = Mock(request_id="first"), Mock(request_id="second")
        done = asyncio.Event()
        scan = AsyncMock(side_effect=[RuntimeError("扫描失败"), (first, second)])
        monkeypatch.setattr(SQLiteConversationStore, "list_pending_seals", scan)

        async def check(request):
            if request is first:
                raise RuntimeError("单条失败")
            done.set()

        handoff = AsyncMock(spec=HandoffService)
        handoff.check_pending_seal.side_effect = check
        async with runtime.build_seal_polling_worker(handoff, polling_interval=0.01):
            await asyncio.wait_for(done.wait(), timeout=5)
        assert handoff.check_pending_seal.await_count == 2


async def test_a_seal_waits_for_a_summary_covering_the_whole_window(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, _ = build_compaction(database)
        handoff = build_handoff_service(database)

        seal = await handoff.request_seal(conversation_id, "seal-1", SealTarget.WINDOW)

        assert isinstance(seal, SealRequest)
        assert (seal.state, seal.window_id, seal.through_turn_seq) == (
            SealState.PENDING, window_id, 2,
        )
        # 重复提交同一个标识返回同一次封存，不重复登记任务。
        again = await handoff.request_seal(conversation_id, "seal-1", SealTarget.WINDOW)
        assert again == seal
        jobs = await store.scan_compaction_jobs(10)
        assert len(jobs) == 1
        claimed = await store.claim_compaction_job(jobs[0].job_id)
        assert claimed.through_turn_seq == 2
        # 等摘要期间这个窗口不收新消息。
        with pytest.raises(SealInProgress):
            await build_conversation_services(database).messages.accept_message(
                conversation_id, MessageCommand(request_id="blocked", content="还能说吗"),
            )


async def test_the_seal_finishes_when_the_summary_covers_the_window(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, _ = build_compaction(database)
        handoff = build_handoff_service(database)
        await handoff.request_seal(conversation_id, "seal-1", SealTarget.WINDOW)

        candidate = (await store.scan_compaction_jobs(10))[0]
        claimed = await store.claim_compaction_job(candidate.job_id)
        await store.publish_summary(candidate.job_id, claimed.retry_count, SUMMARY)

        switched = await handoff.handle_compaction_published(window_id)

        assert switched is not None
        # 整窗摘要，没有要带的原文尾部。
        assert switched["inherited_from_turn_seq"] is None
        latest = await handoff.read_seal(conversation_id)
        assert latest.state is SealState.DONE
        assert latest.result_window_id == switched["window_id"]
        assert await current_window_id(database) == switched["window_id"]
        # 封存完之后新窗口能继续收消息。
        await build_conversation_services(database).messages.accept_message(
            conversation_id, MessageCommand(request_id="after", content="新窗口"),
        )


async def test_an_existing_whole_window_summary_seals_right_away(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, _ = build_compaction(database)
        handoff = build_handoff_service(database)
        job_id = await store.register_compaction_job(window_id, 2)
        claimed = await store.claim_compaction_job(job_id)
        await store.publish_summary(job_id, claimed.retry_count, SUMMARY)

        seal = await handoff.request_seal(conversation_id, "seal-1", SealTarget.WINDOW)

        assert seal.state is SealState.DONE
        assert seal.result_window_id is not None
        assert await current_window_id(database) == seal.result_window_id
        # 没有另起一条摘要任务。
        assert await store.scan_compaction_jobs(10) == []


@pytest.mark.parametrize("turns", [2, 3])
async def test_cancel_allows_automatic_compaction_at_same_or_different_point(tmp_path, turns):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        cid, window_id = await conversation_with_turns(database, turns)
        store, service = build_compaction(database)
        handoff = build_handoff_service(database)
        await handoff.request_seal(cid, "manual", SealTarget.WINDOW)
        candidate, = await store.scan_compaction_jobs(10)
        old = await store.claim_compaction_job(candidate.job_id)
        await handoff.cancel_seal(cid, "manual")
        assert (await service.read_compaction_state(window_id)).through_turn_seq is None

        for i in range(turns + 1, 7):
            await adopt_one(database, cid, str(i), tokens=6800 // (6 - turns))
            await handoff.handle_turn_adopted(window_id)
        candidate, = await store.scan_compaction_jobs(10)
        new = await store.claim_compaction_job(candidate.job_id)
        assert new.seal_request_id is None
        assert (new.job_id == old.job_id) == (turns == 2)
        assert (await service.read_compaction_state(window_id)).through_turn_seq == 2
        assert not await store.publish_summary(old.job_id, old.retry_count, SUMMARY)
        assert await store.publish_summary(new.job_id, new.retry_count, SUMMARY)
        await adopt_one(database, cid, "7", tokens=1000)
        await handoff.handle_turn_adopted(window_id)
        assert await current_window_id(database) != window_id


async def test_cancel_leaves_the_window_and_messages_alone(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, _ = build_compaction(database)
        handoff = build_handoff_service(database)
        await handoff.request_seal(conversation_id, "seal-1", SealTarget.WINDOW)

        cancelled = await handoff.cancel_seal(conversation_id, "seal-1")

        assert cancelled == CancelSealResult(request_id="seal-1")
        assert cancelled.cancelled
        latest = await handoff.read_seal(conversation_id)
        assert latest.state is SealState.CANCELLED
        assert await current_window_id(database) == window_id
        # 任务已经作废，不会再写回摘要。
        assert await store.scan_compaction_jobs(10) == []
        # 输入恢复。
        await build_conversation_services(database).messages.accept_message(
            conversation_id, MessageCommand(request_id="after", content="继续聊"),
        )
        # 再取消一次按无事发生处理。
        again = await handoff.cancel_seal(conversation_id, "seal-1")
        assert again.request_id is None and not again.cancelled


async def test_only_complete_turns_can_be_sealed(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        conversation_id = conversation.conversation_id
        handoff = build_handoff_service(database)

        with pytest.raises(NothingToSeal):
            await handoff.request_seal(conversation_id, "seal-1", SealTarget.WINDOW)

        # 有进行中的一轮时也不封，等它说完。
        await services.messages.accept_message(
            conversation_id, MessageCommand(request_id="r1", content="在吗"),
        )
        with pytest.raises(TurnInProgress):
            await handoff.request_seal(conversation_id, "seal-2", SealTarget.WINDOW)


async def test_opening_a_new_conversation_carries_only_the_summary(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, _ = build_compaction(database)
        handoff = build_handoff_service(database)
        await handoff.request_seal(conversation_id, "seal-1", SealTarget.CONVERSATION)

        candidate = (await store.scan_compaction_jobs(10))[0]
        claimed = await store.claim_compaction_job(candidate.job_id)
        await store.publish_summary(candidate.job_id, claimed.retry_count, SUMMARY)

        opened = await handoff.handle_compaction_published(window_id)

        assert opened is not None
        event, = await build_conversation_services(database).window_events.list_pending_events(32)
        assert event.event_id == window_id and event.facts.is_intact()
        latest = await handoff.read_seal(conversation_id)
        assert latest.state is SealState.DONE
        assert latest.target is SealTarget.CONVERSATION
        assert latest.result_conversation_id == opened["conversation_id"]
        assert latest.result_window_id == opened["window_id"]

        async with database.db_session() as session:
            old_sealed_at = (
                await session.execute(
                    text("SELECT sealed_at FROM conversations WHERE conversation_id = :id"),
                    {"id": conversation_id},
                )
            ).scalar_one()
            successor = (
                await session.execute(
                    text(
                        "SELECT predecessor_conversation_id, sealed_at FROM conversations"
                        " WHERE conversation_id = :id"
                    ),
                    {"id": opened["conversation_id"]},
                )
            ).one()
            first_window = (
                await session.execute(
                    text(
                        "SELECT predecessor_window_id, inherited_from_turn_seq, status"
                        " FROM windows WHERE window_id = :id"
                    ),
                    {"id": opened["window_id"]},
                )
            ).one()
        assert old_sealed_at is not None
        assert successor == (conversation_id, None)
        # 只带摘要：首窗口指回旧窗口，但不继承原文。
        assert first_window == (window_id, None, "current")

        services = build_conversation_services(database)
        conversations = await services.conversations.list_conversations("c1")
        assert [item.conversation_id for item in conversations] == [
            opened["conversation_id"], conversation_id,
        ]
        # 归档的对话没有当前窗口。
        assert conversations[1].current_window_id is None

        # 旧对话只读，新对话接着聊；历史为空，前驱指向旧窗口。
        with pytest.raises(ConversationSealed):
            await services.messages.accept_message(
                conversation_id, MessageCommand(request_id="old", content="还能说吗"),
            )
        accepted = await services.messages.accept_message(
            opened["conversation_id"], MessageCommand(request_id="new", content="新故事"),
        )
        context = await services.context.get_turn_context(
            opened["conversation_id"], accepted.turn_id,
        )
        assert context.history == ()
        assert context.predecessor_window_id == window_id
        assert (context.current_input[0].role, context.current_input[0].content) == ("user", "新故事")

        # 归档的对话不能再封。
        with pytest.raises(ConversationSealed):
            await handoff.request_seal(conversation_id, "seal-2", SealTarget.CONVERSATION)


async def test_an_existing_summary_opens_a_new_conversation_right_away(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, _ = build_compaction(database)
        handoff = build_handoff_service(database)
        job_id = await store.register_compaction_job(window_id, 2)
        claimed = await store.claim_compaction_job(job_id)
        await store.publish_summary(job_id, claimed.retry_count, SUMMARY)

        seal = await handoff.request_seal(conversation_id, "seal-1", SealTarget.CONVERSATION)

        assert seal.state is SealState.DONE
        assert seal.result_conversation_id is not None
        assert seal.result_window_id is not None
        assert (await store.scan_compaction_jobs(10)) == []


async def test_seal_and_outbox_rollback_together_and_wake_only_after_commit(tmp_path):
    from sqlalchemy.exc import IntegrityError

    async with open_sqlite(tmp_path / "db") as database:
        await migrate(database)
        conversation_id, window_id = await conversation_with_turns(database)
        store, compaction = build_compaction(database)
        notifications = []
        handoff = HandoffService(
            SQLiteConversationStore(database), compaction, notify_sealed=lambda: notifications.append(1),
        )
        await handoff.request_seal(conversation_id, "seal", SealTarget.WINDOW)
        candidate, = await store.scan_compaction_jobs(10)
        claimed = await store.claim_compaction_job(candidate.job_id)
        await store.publish_summary(candidate.job_id, claimed.retry_count, SUMMARY)
        async with database.transaction() as session:
            await session.execute(text("""
                CREATE TRIGGER reject_outbox BEFORE INSERT ON window_sealed_events
                BEGIN SELECT RAISE(ABORT, 'outbox unavailable'); END
            """))
        with pytest.raises(IntegrityError):
            await handoff.handle_compaction_published(window_id)
        assert notifications == []
        assert await current_window_id(database) == window_id
        events = build_conversation_services(database).window_events
        assert await events.list_pending_events(32) == ()
        async with database.transaction() as session:
            await session.execute(text("DROP TRIGGER reject_outbox"))
        await handoff.handle_compaction_published(window_id)
        assert notifications == [1]
        event, = await events.list_pending_events(32)
        assert event.event_id == window_id and event.facts.is_intact()
        await events.ensure_event(window_id)
        await events.ensure_event(window_id)
        await events.defer_event(window_id, "LateFailure")
        assert await events.list_pending_events(32) == ()
