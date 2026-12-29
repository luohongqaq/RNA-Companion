"""回复任务的四段：推进、失败续跑、采用重放与旧库回填。"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

import features.conversation.reply_processing as reply_processing
from features.conversation import CONVERSATION_SCHEMA, ReplyJobSource, build_conversation_services
from contracts.conversation import MessageCommand
from features.conversation.domain.reply_job import REPLY_TRANSITIONS, ReplyStage, next_reply_state
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from features.reply import ReplyWriter
from features.reply.domain.reply_input import HistoryMessage, ReplyContext, ReplyInput
from shared.jobs import JobEvent, Lease, Phase
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.time import BackendTime
from tests.support.reply_inputs import build_input_processor
from tests.support.reply_lease import BlockedStage
from tests.support.reply_service import build_executor


class RecordingProducer(ReplyWriter):
    """数一下模型被调用了几次。"""

    def __init__(self, content: str = "我在。") -> None:
        self.content = content
        self.requests = []

    async def write(self, request):
        """记下请求并返回带原文的草稿。"""
        self.requests.append(request)
        return ReplyDraft.from_content(self.content)


class ExplodingProducer(ReplyWriter):
    """采用重放不该走到这里。"""

    async def write(self, request):
        """直接失败。"""
        raise AssertionError("采用重试不该再调模型")


class FailingProducer(ReplyWriter):
    """生成时失败：冻结输入已经写好，原文还没有。"""

    async def write(self, request):
        """直接失败。"""
        raise RuntimeError("模型超时")


class RecordingRecall:
    """记下召回阶段跑过几次。"""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, request) -> None:
        """记一次调用。"""
        self.calls += 1


class SlowRecall:
    """跑一会儿的召回：验证这一段也在心跳下。"""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.calls = 0

    async def __call__(self, request) -> None:
        """模拟正常完成的慢召回。"""
        self.calls += 1
        await asyncio.sleep(self.seconds)


class CountingRenewStore(SQLiteReplyJobStore):
    """数一下续租被调过几次。"""

    def __init__(self, database):
        super().__init__(database)
        self.renew_calls = 0

    async def renew_reply_lease(self, *args, **kwargs):
        """记一次调用再交给父类。"""
        result = await super().renew_reply_lease(*args, **kwargs)
        self.renew_calls += 1
        return result


class InterruptedAdoption(SQLiteReplyJobStore):
    """模拟生成之后进程被杀：采用那一笔没写成，任务停在 adopt。"""

    async def adopt_reply(self, *args, **kwargs):
        """直接中断。"""
        raise asyncio.CancelledError()


class BrokenAdoptionOnce(SQLiteReplyJobStore):
    """第一次采用失败，第二次正常：重试只重放采用。"""

    def __init__(self, database):
        super().__init__(database)
        self.failures = 0

    async def adopt_reply(self, *args, **kwargs):
        """第一次失败。"""
        if self.failures == 0:
            self.failures += 1
            raise RuntimeError("采用时数据库抖了一下")
        return await super().adopt_reply(*args, **kwargs)


async def open_job(database, character_id: str = "c1", request_id: str = "r1"):
    """建对话、发消息，留下一条待领的任务。

    Args:
        database: 已打开的业务库。
        character_id: 对话所属角色。
        request_id: 这次写入的请求标识。

    Returns:
        对话标识。
    """
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation(character_id)).conversation
    await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id=request_id, content="在吗"),
    )
    return conversation.conversation_id


async def claim_next(store: SQLiteReplyJobStore):
    """领取一条待领任务。"""
    source = ReplyJobSource(store)
    candidates = await source.scan(10)
    assert len(candidates) == 1
    return await source.claim(candidates[0])


async def job_row(database, job_id: str):
    """读任务的状态、阶段、原文和冻结输入。"""
    async with database.db_session() as session:
        return (
            await session.execute(
                text(
                    "SELECT state, stage, raw_output, frozen_input"
                    " FROM reply_jobs WHERE job_id = :j"
                ),
                {"j": job_id},
            )
        ).one()


async def message_contents(database):
    """读出全部消息正文。"""
    async with database.db_session() as session:
        return [
            row[0]
            for row in await session.execute(
                text("SELECT content FROM messages ORDER BY turn_id, message_seq")
            )
        ]


def test_each_stage_is_claimed_and_the_four_stages_run_in_order():
    assert next_reply_state(ReplyStage.RECALL, Phase.READY, JobEvent.CLAIMED) == (
        ReplyStage.RECALL, Phase.RUNNING,
    )
    assert next_reply_state(ReplyStage.RECALL, Phase.RUNNING, JobEvent.DONE) == (
        ReplyStage.PREPARE, Phase.RUNNING,
    )
    assert next_reply_state(ReplyStage.PREPARE, Phase.RUNNING, JobEvent.DONE) == (
        ReplyStage.GENERATE, Phase.RUNNING,
    )
    assert next_reply_state(ReplyStage.GENERATE, Phase.RUNNING, JobEvent.DONE) == (
        ReplyStage.ADOPT, Phase.RUNNING,
    )
    assert next_reply_state(ReplyStage.ADOPT, Phase.RUNNING, JobEvent.DONE) == (
        ReplyStage.ADOPT, Phase.DONE,
    )


@pytest.mark.parametrize("stage", tuple(ReplyStage))
def test_a_failed_or_abandoned_stage_stays_where_it_is(stage):
    # 阶段不倒退：重试只做没做成的那一段。
    for event, expected in (
        (JobEvent.FAILED, Phase.READY),
        (JobEvent.EXPIRED, Phase.READY),
        (JobEvent.PERMANENT, Phase.FAILED),
    ):
        assert next_reply_state(stage, Phase.RUNNING, event) == (stage, expected)


@pytest.mark.parametrize("stage", tuple(ReplyStage))
def test_cancelling_and_reopening_keep_the_stage(stage):
    assert next_reply_state(stage, Phase.RUNNING, JobEvent.CANCELLED) == (
        stage, Phase.CANCELLED,
    )
    assert next_reply_state(stage, Phase.READY, JobEvent.CANCELLED) == (
        stage, Phase.CANCELLED,
    )
    assert next_reply_state(stage, Phase.FAILED, JobEvent.REOPENED) == (stage, Phase.READY)


def test_bulk_updates_ask_for_a_stage_preserving_transition():
    # 租约过期一次改多行，只能写运行态：表里每个阶段都得给出同一个结果。
    assert REPLY_TRANSITIONS.next_phase(Phase.RUNNING, JobEvent.EXPIRED) is Phase.READY
    with pytest.raises(KeyError):
        # 完成会换阶段，不能拿来批量更新。
        REPLY_TRANSITIONS.next_phase(Phase.RUNNING, JobEvent.DONE)


async def test_the_executor_runs_all_four_stages(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        await open_job(database)
        store = SQLiteReplyJobStore(database)
        claimed = await claim_next(store)
        writer = RecordingProducer()
        recall = RecordingRecall()

        await build_executor(store, writer, run_recall=recall).execute(claimed)
        state, stage, raw, frozen = await job_row(database, claimed.job_id)
        contents = await message_contents(database)

    assert (state, stage) == ("done", "adopt")
    assert recall.calls == 1
    assert len(writer.requests) == 1
    assert raw is not None and frozen is not None
    assert contents == ["在吗", "我在。"]


async def test_advancing_stops_when_the_job_was_taken_over(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        await open_job(database)
        store = SQLiteReplyJobStore(database)
        claimed = await claim_next(store)

        # 领取代次前进 = 这条任务已经不归这次执行。
        async with database.transaction() as session:
            await session.execute(
                text("UPDATE reply_jobs SET retry_count = retry_count + 1 WHERE job_id = :j"),
                {"j": claimed.job_id},
            )
        advanced = await store.advance_reply_stage(
            claimed.job_id, claimed.retry_count, ReplyStage.RECALL.value, BackendTime.now(),
        )
        _, stage, _, _ = await job_row(database, claimed.job_id)

    assert advanced is None
    assert stage == "recall"


async def test_an_adopt_retry_replays_without_calling_the_model(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        await open_job(database)
        store = BrokenAdoptionOnce(database)
        claimed = await claim_next(store)
        writer = RecordingProducer()

        # 第一次：生成成功、采用失败，任务停在 adopt 等重试。
        with pytest.raises(RuntimeError):
            await build_executor(store, writer).execute(claimed)
        state, stage, raw, _ = await job_row(database, claimed.job_id)
        assert (state, stage) == ("ready", "adopt")
        assert raw is not None

        # 第二次：只重放采用，模型调用次数仍是一次。
        await make_available(database, claimed.job_id)
        again = await claim_next(store)
        await build_executor(store, writer).execute(again)
        state, stage, _, _ = await job_row(database, claimed.job_id)
        contents = await message_contents(database)

    assert (state, stage) == ("done", "adopt")
    assert len(writer.requests) == 1
    assert contents == ["在吗", "我在。"]


async def make_available(database, job_id: str) -> None:
    """把退避中的任务改成立刻可领。"""
    async with database.transaction() as session:
        await session.execute(
            text("UPDATE reply_jobs SET available_at = :now WHERE job_id = :j"),
            {"now": datetime.now(timezone.utc).isoformat(), "j": job_id},
        )


async def test_a_crash_before_adopt_resumes_from_the_adopt_stage(tmp_path):
    # 对照组：一次跑完。
    async with open_sqlite(tmp_path / "control.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        await open_job(database)
        store = SQLiteReplyJobStore(database)
        await build_executor(store, RecordingProducer()).execute(await claim_next(store))
        expected = await message_contents(database)

    async with open_sqlite(tmp_path / "crashed.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        await open_job(database)
        store = InterruptedAdoption(database)
        claimed = await claim_next(store)

        # 进程在生成之后、采用之前被杀：任务停在 running/adopt，原文已经落库。
        with pytest.raises(asyncio.CancelledError):
            await build_executor(store, RecordingProducer()).execute(claimed)
        state, stage, raw, _ = await job_row(database, claimed.job_id)
        assert (state, stage) == ("running", "adopt")
        assert raw is not None

        # 重启：启动收回 → 领取 → 从 adopt 继续，不再调模型。
        restart = SQLiteReplyJobStore(database)
        await restart.reclaim_running_reply_jobs(BackendTime.now())
        resumed = await claim_next(restart)
        await build_executor(restart, ExplodingProducer()).execute(resumed)
        state, stage, _, _ = await job_row(database, claimed.job_id)
        contents = await message_contents(database)

    assert (state, stage) == ("done", "adopt")
    assert contents == expected


async def test_recall_keeps_the_lease_alive(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_processing, "REPLY_LEASE", Lease(15.0, heartbeat=0.02))
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        await open_job(database)
        store = CountingRenewStore(database)
        claimed = await claim_next(store)
        recall = SlowRecall(0.15)

        await build_executor(store, RecordingProducer(), run_recall=recall).execute(claimed)
        state, stage, _, _ = await job_row(database, claimed.job_id)
        renews = store.renew_calls

    # 召回跨过心跳间隔，心跳在它跑的时候续过租，任务照常推进到采用。
    assert recall.calls == 1
    assert renews >= 2
    assert (state, stage) == ("done", "adopt")


async def test_recall_stops_when_the_lease_is_taken_over(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_processing, "REPLY_LEASE", Lease(15.0, heartbeat=0.02))
    recall = BlockedStage()

    async def waiting_recall(request) -> None:
        await recall.wait()

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        await open_job(database)
        store = SQLiteReplyJobStore(database)
        claimed = await claim_next(store)
        writer = RecordingProducer()
        executor = build_executor(store, writer, run_recall=waiting_recall)
        await recall.take_over(database, executor, claimed, "recall")

        assert await job_row(database, claimed.job_id) == ("running", "recall", None, None)
        assert not writer.requests
        assert await message_contents(database) == ["在吗"]


async def test_preparation_stops_before_generation_when_the_lease_is_taken_over(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_processing, "REPLY_LEASE", Lease(15.0, heartbeat=0.02))
    preparation = BlockedStage()

    async def load_material(conversation_id):
        await preparation.wait()

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        await open_job(database)
        store = SQLiteReplyJobStore(database)
        claimed = await claim_next(store)
        writer = RecordingProducer()
        assembler = build_input_processor(material=load_material)
        executor = build_executor(store, writer, assembler)
        await preparation.take_over(database, executor, claimed, "prepare")

        assert await job_row(database, claimed.job_id) == ("running", "prepare", None, None)
        assert not writer.requests
        contents = await message_contents(database)

    assert contents == ["在吗"]


async def test_the_empty_recall_stage_changes_nothing(tmp_path):
    frozen = []
    contents = []

    for index, recall in enumerate((None, RecordingRecall())):
        async with open_sqlite(tmp_path / f"app{index}.db") as database:
            await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
            await open_job(database, request_id=f"r{index}")
            store = SQLiteReplyJobStore(database)
            claimed = await claim_next(store)
            await build_executor(store, RecordingProducer(), run_recall=recall).execute(claimed)
            frozen.append((await job_row(database, claimed.job_id)).frozen_input)
            contents.append(await message_contents(database))

    # 两条对话的标识不同，冻结内容除此之外应该逐字节一致。
    def comparable(frozen_input: str) -> dict:
        payload = json.loads(frozen_input)
        return {key: value for key, value in payload.items() if key not in {"conversation_id", "turn_id"}}

    assert comparable(frozen[0]) == comparable(frozen[1])
    assert contents[0] == contents[1]


async def test_the_frozen_input_records_each_sections_tokens(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        await open_job(database)
        store = SQLiteReplyJobStore(database)
        claimed = await claim_next(store)

        # 一段历史 + 一段摘要：四段计数都应该大于 0。
        async def full_context(_conversation_id: str, _turn_id: str) -> ReplyContext:
            return ReplyContext(
                history=(HistoryMessage("user", "昨天说过的话"),),
                current_input=(HistoryMessage("user", "在吗"),),
                inherited_summary="更早的摘要",
            )

        await build_executor(
            store, RecordingProducer(), build_input_processor(context=full_context),
        ).execute(claimed)
        frozen = (await job_row(database, claimed.job_id)).frozen_input

    payload = json.loads(frozen)
    sections = payload["section_tokens"]
    assert set(sections) == {"material", "summary", "history", "current_input"}
    assert all(type(value) is int and value > 0 for value in sections.values())
    # 冻结输入能原样读回，预算跟着一起还原。
    restored = ReplyInput.from_frozen_json(frozen)
    assert restored.estimated_tokens == payload["estimated_tokens"]
    assert restored.section_tokens.material == sections["material"]
    assert restored.section_tokens.history == sections["history"]


async def test_upgrading_an_old_database_fills_the_stage(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        await open_job(database, character_id="c1", request_id="r1")
        await open_job(database, character_id="c2", request_id="r2")
        store = SQLiteReplyJobStore(database)
        source = ReplyJobSource(store)
        candidates = await source.scan(10)
        assert len(candidates) == 2

        # 一条跑到 generate 就失败：冻过输入，原文还没有。
        generated = await source.claim(candidates[0])
        with pytest.raises(RuntimeError):
            await build_executor(store, FailingProducer()).execute(generated)
        _, stage, _, frozen = await job_row(database, generated.job_id)
        assert (stage, frozen is not None) == ("generate", True)
        # 另一条停在待领，什么都没冻。
        untouched = next(item for item in candidates if item.job_id != generated.job_id)

        # 回到第 21 版：没有阶段列，两条任务都停在待领。
        async with database.transaction() as session:
            # 当前任务由新版仓储生成，回退版本号之前同时还原 V23 改过的窗口结构。
            for statement in (
                "ALTER TABLE messages DROP COLUMN response_ja",
                "DROP TABLE window_sealed_events",
                "DROP INDEX ux_windows_current",
                "ALTER TABLE windows RENAME TO sessions",
                "ALTER TABLE sessions RENAME COLUMN window_id TO session_id",
                "ALTER TABLE sessions RENAME COLUMN window_seq TO session_seq",
                "ALTER TABLE sessions RENAME COLUMN predecessor_window_id TO predecessor_session_id",
                "ALTER TABLE turns RENAME COLUMN window_id TO session_id",
                "ALTER TABLE seal_requests RENAME COLUMN window_id TO session_id",
                "ALTER TABLE seal_requests RENAME COLUMN result_window_id TO result_session_id",
                "CREATE UNIQUE INDEX ux_sessions_current ON sessions(conversation_id) WHERE status = 'current'",
                "ALTER TABLE reply_jobs DROP COLUMN stage",
            ):
                await session.execute(text(statement))
            await session.execute(
                text("UPDATE schema_versions SET version = 21 WHERE module = 'conversation'")
            )

        # 新代码启动时升级：冻过输入的从 generate 继续，没冻过的从 prepare 重新组装。
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        async with database.db_session() as session:
            stages = dict(
                (await session.execute(text("SELECT job_id, stage FROM reply_jobs"))).all()
            )
        assert stages[generated.job_id] == "generate"
        assert stages[untouched.job_id] == "prepare"

        # 从 generate 继续的那条能正常完成：模型再调一次，然后采用。
        await make_available(database, generated.job_id)
        resumed = await store.claim_reply_job(
            generated.job_id, datetime.now(timezone.utc),
            datetime.now(timezone.utc) + timedelta(seconds=30),
        )
        writer = RecordingProducer()
        await build_executor(store, writer).execute(resumed)
        state, stage, _, _ = await job_row(database, generated.job_id)

    assert (state, stage) == ("done", "adopt")
    assert len(writer.requests) == 1
