"""窗口交接：封存旧窗口、开后继、记下继承起点。"""

import hashlib
import sqlite3
from unittest.mock import AsyncMock
from contextlib import closing

import pytest
from sqlalchemy import text

from features.context_compaction import migrate as migrate_compaction
from features.context_compaction.compaction_processing import CompactionJobExecutor
from features.context_compaction.compaction_store_sqlite import SQLiteCompactionStore
from features.context_compaction.domain.summary import GeneratedSummary
from features.memory.production.input_processor import MemoryInputProcessor
from shared.errors import TemporaryFailure
from tests.features.conversation.test_compaction_jobs import compaction_service, make_available

from features.conversation import CONVERSATION_SCHEMA, HandoffService, ReplyJobSource, build_conversation_services
from contracts.context_compaction import CompactionState
from contracts.conversation import MessageCommand, WindowUsage
from features.conversation.conversation_store_sqlite import SQLiteConversationStore
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.time import BackendTime
from tests.support.reply_service import adopt_draft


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


class FakeCompaction:
    """只回答交接需要的两件事：摘要状态和额度。"""

    def __init__(self, *, hard: int, state: tuple[int | None, str]) -> None:
        """保存预先定好的硬线和摘要状态。"""
        self._hard = hard
        self._state = state

    async def request_compaction(self, _window_id: str, _usage: WindowUsage) -> None:
        """交接测试不登记任务。"""

    async def read_compaction_state(self, _window_id: str) -> CompactionState:
        """返回预先定好的摘要状态。"""
        return CompactionState(*self._state)

    @property
    def window_tokens(self) -> int:
        return 8192

    def is_handoff_due(self, usage: WindowUsage) -> bool:
        return usage.dialogue_tokens >= self._hard


def build_handoff_service(database, *, hard: int, state: tuple[int | None, str]) -> HandoffService:
    """造一个只关心换窗的交接服务。

    Args:
        database: 已打开的业务库。
        hard: 窗口硬线的 token 数。
        state: 读摘要状态的方法返回的值。

    Returns:
        交接服务。
    """
    return HandoffService(
        SQLiteConversationStore(database), FakeCompaction(hard=hard, state=state),
    )


async def test_switch_seals_the_window_and_records_where_inheritance_starts(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        conversation = (await service.open_conversation("c1")).conversation
        conversation_id = conversation.conversation_id
        for index in range(6):
            await adopt_one(database, conversation_id, f"r{index}", tokens=20)
        old_window_id = await current_window_id(database)

        switched = await build_handoff_service(database, hard=100, state=(2, "ready")).handle_compaction_published(
            old_window_id
        )

    assert switched is not None
    assert switched["predecessor_window_id"] == old_window_id
    assert switched["inherited_from_turn_seq"] == 3
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT window_id FROM window_sealed_events").fetchall() == [(old_window_id,)]
        assert connection.execute(
            "SELECT status FROM windows WHERE window_id = ?", (old_window_id,)
        ).fetchone() == ("sealed",)
        assert connection.execute(
            "SELECT predecessor_window_id, inherited_from_turn_seq FROM windows WHERE status = 'current'"
        ).fetchone() == (old_window_id, 3)
        assert connection.execute(
            "SELECT kind FROM conversation_events ORDER BY event_id DESC LIMIT 1"
        ).fetchone() == ("handoff_ready",)


async def test_switching_twice_returns_the_same_successor(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        conversation = (await service.open_conversation("c1")).conversation
        conversation_id = conversation.conversation_id
        for index in range(6):
            await adopt_one(database, conversation_id, f"r{index}", tokens=20)
        window_id = await current_window_id(database)
        handoff = build_handoff_service(database, hard=100, state=(2, "ready"))
        first = await handoff.handle_compaction_published(window_id)
        second = await handoff.handle_compaction_published(window_id)

    assert first is not None
    assert second is not None
    assert first["window_id"] == second["window_id"]
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM windows").fetchone() == (2,)


async def test_switch_carries_the_tail_while_the_summary_is_still_being_written(tmp_path):
    path = tmp_path / "app.db"
    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        conversation = (await service.open_conversation("c1")).conversation
        conversation_id = conversation.conversation_id
        for index in range(6):
            await adopt_one(database, conversation_id, f"r{index}", tokens=20)
        window_id = await current_window_id(database)

        # 摘要还在写：冻结点之前的原文先不带，等摘要写好由后继补上。
        switched = await build_handoff_service(database, hard=100, state=(2, "pending")).handle_compaction_published(
            window_id
        )

    assert switched is not None
    assert switched["inherited_from_turn_seq"] == 3


async def test_switch_waits_below_the_hard_line(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        service = build_conversation_services(database).conversations
        conversation = (await service.open_conversation("c1")).conversation
        conversation_id = conversation.conversation_id
        for index in range(2):
            await adopt_one(database, conversation_id, f"r{index}", tokens=20)
        window_id = await current_window_id(database)

        assert await build_handoff_service(database, hard=1000, state=(1, "ready")).handle_compaction_published(
            window_id
        ) is None


async def test_late_summary_can_supply_memory_after_two_switches(tmp_path):
    """第一窗的摘要在第三窗期间重试成功，第二窗的记忆取材仍能读取。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        conversation_id = conversation.conversation_id
        for index in range(6):
            await adopt_one(database, conversation_id, f"r{index}", tokens=20)
        first = await current_window_id(database)

        await migrate_compaction(database)
        store = SQLiteCompactionStore(database)
        job_id = await store.register_compaction_job(first, 2)
        await build_handoff_service(database, hard=100, state=(2, "pending")).handle_compaction_published(first)
        second = await current_window_id(database)
        await adopt_one(database, conversation_id, "after", tokens=20)
        await build_handoff_service(database, hard=10, state=(1, "ready")).handle_compaction_published(second)
        third = await current_window_id(database)
        assert len({first, second, third}) == 3

        digest = hashlib.sha256("迟到的摘要".encode()).hexdigest()
        compact = AsyncMock(side_effect=[
            TemporaryFailure("限流"), GeneratedSummary("迟到的摘要", {}, digest),
        ])
        executor = CompactionJobExecutor(
            services.context.read_window_source, compact, store.publish_summary,
            store.fail_compaction_job, store.renew_compaction_lease,
        )
        with pytest.raises(TemporaryFailure):
            await executor.execute(await store.claim_compaction_job(job_id))

        summary_service = compaction_service(store)
        inputs = MemoryInputProcessor(
            AsyncMock(),
            lambda window_id, ref: summary_service.read_predecessor_context(window_id, snapshot_id=ref),
            services.context.read_sealed_window_source, AsyncMock(),
        )
        source = await services.context.read_sealed_window_source(second, "c1")
        assert (await inputs.assemble_window_context(second, source)).predecessor_summary is None
        await make_available(database, job_id)
        await executor.execute(await store.claim_compaction_job(job_id))
        context = await inputs.assemble_window_context(second, source)
        assert context.predecessor_summary.text == "迟到的摘要"
        assert await current_window_id(database) == third


async def test_turn_context_starts_at_the_inherited_turn(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        conversation_id = conversation.conversation_id
        for index in range(6):
            await adopt_one(database, conversation_id, f"r{index}", tokens=20)
        window_id = await current_window_id(database)
        await build_handoff_service(database, hard=100, state=(2, "ready")).handle_compaction_published(window_id)

        accepted = await services.messages.accept_message(
            conversation_id, MessageCommand(request_id="after", content="后来呢"),
        )
        context = await services.context.get_turn_context(conversation_id, accepted.turn_id)

    history = context.history
    # 第 3 到第 6 轮各有一条用户消息和一条回复；第 1、2 轮已经进摘要。
    assert len(history) == 8
    assert (history[0].role, history[0].content) == ("user", "在吗")
    assert history[0].created_at is not None
    assert context.predecessor_window_id == window_id
    assert (context.current_input[0].role, context.current_input[0].content) == ("user", "后来呢")

async def test_adopted_turn_passes_the_same_usage_to_compaction_and_handoff(tmp_path):
    from unittest.mock import AsyncMock

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        opened = await build_conversation_services(database).conversations.open_conversation("c1")
        cid = opened.conversation.conversation_id
        compaction = FakeCompaction(hard=100, state=(2, "pending"))
        compaction.request_compaction = AsyncMock()
        handoff = HandoffService(SQLiteConversationStore(database), compaction)
        await adopt_one(database, cid, "r0", tokens=20)
        original = await current_window_id(database)
        await handoff.handle_turn_adopted(original)
        compaction.request_compaction.assert_awaited_with(original, WindowUsage(20, 1))
        assert await current_window_id(database) == original
        for i in range(1, 6):
            await adopt_one(database, cid, f"r{i}", tokens=20)
        await handoff.handle_turn_adopted(original)
        compaction.request_compaction.assert_awaited_with(original, WindowUsage(120, 6))
        assert await current_window_id(database) != original
