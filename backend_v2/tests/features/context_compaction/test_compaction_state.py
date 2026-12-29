"""摘要状态：能切时算覆盖到哪一轮，终态失败时退回冻结点。"""

from contracts.context_compaction import CompactionState
from features.context_compaction.domain.summary import GeneratedSummary
from features.context_compaction.compaction_store_sqlite import SQLiteCompactionStore
from features.context_compaction.script.module_db_schema import COMPACTION_SCHEMA
from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from contracts.conversation import MessageCommand
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from sqlalchemy import text
from shared.errors import PermanentFailure
from shared.jobs import JobFailure


async def current_window(database, character_id: str) -> str:
    """开一条对话并取它的第一个窗口。

    Args:
        database: 已打开的业务库。
        character_id: 角色标识。

    Returns:
        当前窗口标识。
    """

    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation(character_id)).conversation
    await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
    )
    async with database.db_session() as session:
        return (await session.execute(text("SELECT window_id FROM windows"))).scalar_one()


async def test_ready_summary_reports_its_coverage(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA, COMPACTION_SCHEMA))
        window_id = await current_window(database, "c1")
        store = SQLiteCompactionStore(database)
        job_id = await store.register_compaction_job(window_id, 2)
        claimed = await store.claim_compaction_job(job_id)
        await store.publish_summary(job_id, claimed.retry_count, GeneratedSummary("摘要正文", {}, "hash"))

        assert await store.read_compaction_state(window_id) == CompactionState(2, "ready")


async def test_terminal_failure_reports_the_frozen_point(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA, COMPACTION_SCHEMA))
        window_id = await current_window(database, "c1")
        store = SQLiteCompactionStore(database)
        job_id = await store.register_compaction_job(window_id, 3)
        claimed = await store.claim_compaction_job(job_id)
        await store.fail_compaction_job(job_id, claimed.retry_count, JobFailure.from_exception(PermanentFailure("boom")))

        assert await store.read_compaction_state(window_id) == CompactionState(3, "failed")


async def test_a_job_still_running_reports_the_frozen_point(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA, COMPACTION_SCHEMA))
        window_id = await current_window(database, "c1")
        await SQLiteCompactionStore(database).register_compaction_job(window_id, 2)

        # 摘要还没写出来：先只带走冻结点之后的原文。
        assert await SQLiteCompactionStore(database).read_compaction_state(window_id) == CompactionState(
            2, "pending",
        )


async def test_no_summary_yet_is_pending(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA, COMPACTION_SCHEMA))
        window_id = await current_window(database, "c1")

        assert await SQLiteCompactionStore(database).read_compaction_state(window_id) == CompactionState(
            None, "pending",
        )


async def test_a_summary_written_after_the_switch_is_still_readable(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA, COMPACTION_SCHEMA))
        window_id = await current_window(database, "c1")
        store = SQLiteCompactionStore(database)
        job_id = await store.register_compaction_job(window_id, 2)
        claimed = await store.claim_compaction_job(job_id)
        await store.publish_summary(job_id, claimed.retry_count, GeneratedSummary("晚到的摘要", {}, "hash"))

        # 后继窗口用的是前驱的摘要，不要求它被标成已采用。
        inherited = await store.read_inherited_snapshot(window_id)
        assert inherited is not None
        assert inherited.summary_text == "晚到的摘要"

def test_frozen_boundary_does_not_imply_a_published_summary():
    for status in ("pending", "failed"):
        progress = CompactionState(5, status)
        assert progress.through_turn_seq == 5
        assert not progress.covers(5)
    assert not CompactionState(None, "pending").covers(1)
    ready = CompactionState(5, "ready")
    assert ready.covers(4) and ready.covers(5)
    assert not ready.covers(6)
