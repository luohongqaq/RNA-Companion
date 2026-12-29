"""验证记忆运行时的登记唤醒、派发与阶段推进。

登记器用假的窗口来源和任务构造函数；派发器跑真实的仓储与记录，只把阶段
执行器换成替身。故障注入覆盖阶段失败、永久失败和租约被接手。
"""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import SecretStr
from sqlalchemy import select, update

from contracts.character import CharacterProfile
from contracts.conversation import SealedWindowFacts, WindowSealedEvent, WindowSource
from features.memory import MemoryConfig, build_memory_runtime, migrate
from features.memory import memory_processing
from shared.llm import LlmResponse, LlmUsage
from shared.llm_output import LlmOutputError
from features.memory.domain.llm import MemoryLlmConfig
from features.memory.llm_writer import LlmMemoryWriter
from features.memory.domain.event.progress import EventJobProgress
from features.memory.domain.job import ClaimedMemoryJob, MemoryTask, MemoryTaskKind
from features.memory.domain.registration import MemoryChain, MemoryRegistration
from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.llm_progress import LlmCallProgress, LlmSample
from features.memory.production.base import MemoryGenerator, MemoryStageHandler
from features.memory.memory_processing import MemoryJobExecutor
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.runtime import MemoryRuntime
from features.memory import MemoryProductionService
from features.memory.window_task_builder import DailyTaskBuilder, WindowTaskBuilder
from features.memory.store.orm_models import MemoryJobRow
from infrastructure.llm import LlmChatClient
from infrastructure.llm.providers import ZhipuAdapter
from infrastructure.sqlite import open_sqlite
from shared.errors import PermanentFailure, TemporaryFailure
from shared.jobs import JobFailure
from shared.jobs import Lease, Phase
from tests.support.wait_until import wait_until
from .test_daily_generation import output, turn
from .test_generators import review_response
from .test_memory_store import generated_daily


SEALED_AT = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def facts(window_id: str, *, minutes: int = 0) -> SealedWindowFacts:
    """构造一个统计自洽的封存窗口。

    Args:
        window_id: 窗口标识。
        minutes: 相对基准封存时间的偏移。

    Returns:
        总轮数、完整轮数和最后完整轮序号一致的窗口事实。
    """

    return SealedWindowFacts(
        window_id=window_id,
        conversation_id="conv",
        # 一个角色同时只能有一条事件提取任务，窗口之间换角色才登记得下。
        character_id=f"character-{window_id}",
        predecessor_window_id=None,
        sealed_at=SEALED_AT + timedelta(minutes=minutes),
        through_turn_seq=2,
        complete_count=2,
        turn_total=2,
        attribution_dates=(date(2026, 1, 1),),
    )


class EventBuilder(WindowTaskBuilder):
    chain = MemoryChain.EVENT

    def build_tasks(self, facts):
        return (MemoryTask.extract_events(
            window_id=facts.window_id, character_id=facts.character_id,
        ),)


async def read_job(database, job_id: str) -> MemoryJobRow | None:
    """读一行任务。"""
    async with database.db_session() as session:
        return await session.get(MemoryJobRow, job_id)


async def read_jobs(database) -> list[MemoryJobRow]:
    """按登记顺序读出全部任务。"""
    async with database.db_session() as session:
        rows = await session.execute(select(MemoryJobRow).order_by(MemoryJobRow.created_at))
        return list(rows.scalars())


async def first_job_id(database) -> str:
    """取登记出来的第一条任务标识。"""
    async with database.db_session() as session:
        return await session.scalar(select(MemoryJobRow.job_id).limit(1))


async def register_one(database, window_id: str = "w1") -> str:
    """登记一个窗口的事件任务并返回任务标识。"""
    store = SQLiteMemoryStore(database)
    task = MemoryTask.extract_events(window_id=window_id, character_id="c1")
    await store.register_window_tasks(
        MemoryRegistration(
            window_id=window_id, chain=MemoryChain.EVENT, character_id="c1",
        ),
        [task],
    )
    return task.job_id


def sample(prompt):
    return LlmSample(LlmCallProgress.start(prompt, {}))


class RecordingGenerator(MemoryGenerator):
    def __init__(self, *, writer=None, append_usage=None, **stages):
        super().__init__(writer=writer, append_usage=append_usage)
        self.stages = stages

    def stages_for(self, kind):
        return self.stages if kind == MemoryTaskKind.EXTRACT_EVENTS else {}


def recording_stage(calls: list[tuple[str, dict]]) -> MemoryStageHandler:
    """构造一个记录调用顺序的阶段执行器。"""

    async def stage(job_context):
        job = job_context.job
        calls.append((job.stage, job.progress.to_json()))
        if isinstance(job.progress, EventJobProgress) and job.stage == "generate":
            return replace(job.progress, cards=())
        return job.progress

    return stage


async def has_job(database) -> bool:
    """任务表里是否已经有登记结果。"""
    async with database.db_session() as session:
        return await session.scalar(select(MemoryJobRow.job_id).limit(1)) is not None


async def is_done(database, job_id: str) -> bool:
    """任务是否已经走到 done。"""
    row = await read_job(database, job_id)
    return row is not None and row.state == Phase.DONE.value


async def has_failed(database, job_id: str) -> bool:
    """任务是否已经记过一次失败。"""
    row = await read_job(database, job_id)
    return row is not None and row.failure_count > 0


async def has_stopped(database, job_id: str) -> bool:
    """任务是否已经转成 failed。"""
    row = await read_job(database, job_id)
    return row is not None and row.state == Phase.FAILED.value


async def test_start_drains_backlog_and_wakes_during_empty_read(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        items = [WindowSealedEvent(facts("w1")), WindowSealedEvent(facts("w2"))]
        calls = 0

        async def pending(limit):
            nonlocal calls
            calls += 1
            assert limit == 1
            if calls == 1:
                runtime.notify_window_sealed()
                return ()
            return (items.pop(0),) if items else ()

        ack = AsyncMock()
        service = MemoryProductionService(store, pending, ack, AsyncMock(), batch_size=1)
        runtime = MemoryRuntime(store, service, MemoryConfig(_env_file=None), AsyncMock(), AsyncMock())
        async with runtime.registration_polling_worker():
            async with asyncio.timeout(3):
                while calls < 4:
                    await asyncio.sleep(0.01)
        assert ack.await_count == 2
        assert len(await read_jobs(database)) == 2


@pytest.mark.parametrize("has_successor, failed, should_wake", [
    (False, False, False),
    (True, False, True),
    (True, True, False),
])
async def test_partial_batch_wakes_only_for_released_successor(
    tmp_path, has_successor, failed, should_wake,
):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        event = WindowSealedEvent(facts("w1"), has_due_successor=has_successor)
        ack = AsyncMock(side_effect=RuntimeError() if failed else None)
        defer = AsyncMock()
        service = MemoryProductionService(store, AsyncMock(return_value=(event,)), ack, defer)
        runtime = MemoryRuntime(store, service, MemoryConfig(_env_file=None), AsyncMock(), AsyncMock())
        wake = Mock()
        runtime.registration_polling_worker().wake = wake

        await runtime._register_pending_windows()

        assert wake.call_count == int(should_wake)
        assert defer.await_count == int(failed)


async def test_poll_recovers_a_missed_wakeup(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        pending = AsyncMock(side_effect=[(), (WindowSealedEvent(facts("w1")),), ()])
        service = MemoryProductionService(store, pending, AsyncMock(), AsyncMock())
        config = MemoryConfig(_env_file=None).model_copy(update={"registration_polling_interval": 0.02})
        runtime = MemoryRuntime(store, service, config, AsyncMock(), AsyncMock())
        async with runtime.registration_polling_worker():
            await wait_until(lambda: has_job(database))


async def test_retry_after_deferral(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        first, second = WindowSealedEvent(facts("w1")), WindowSealedEvent(facts("w2"))
        events = AsyncMock(side_effect=[(first, second), (), (first,)])
        service = MemoryProductionService(store, events, AsyncMock(), AsyncMock())
        attempts = []

        class FlakyBuilder(EventBuilder):
            chain = MemoryChain.EVENT

            def build_tasks(self, item):
                attempts.append(item.window_id)
                if len(attempts) == 1:
                    raise RuntimeError("登记失败")
                return super().build_tasks(item)

        builders = (FlakyBuilder(),)
        one = await service.register_pending_windows(builders)
        assert (one.registered, one.failed) == (1, 1)
        assert (await service.register_pending_windows(builders)).registered == 0
        assert (await service.register_pending_windows(builders)).registered == 1
        assert attempts == ["w1", "w2", "w1"]


async def test_registration_dispatches_after_empty_startup_scan(tmp_path, monkeypatch):
    """启动扫描已结束，下一轮要等一小时，只有提交后的通知能触发执行。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        scanned = asyncio.Event()
        scan = store.scan_memory_jobs

        async def scan_once(kinds, limit):
            candidates = await scan(kinds, limit)
            if not candidates:
                scanned.set()
            return candidates

        monkeypatch.setattr(store, "scan_memory_jobs", scan_once)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())
        runtime = MemoryRuntime(store, service, MemoryConfig(_env_file=None), AsyncMock(), AsyncMock())
        calls = []
        stage = recording_stage(calls)
        async with runtime.build_dispatcher(
            {MemoryTaskKind.EXTRACT_EVENTS: RecordingGenerator(generate=stage, review=stage, index=stage, activate=stage)},
            polling_interval=3600,
        ):
            await asyncio.wait_for(scanned.wait(), timeout=5)
            await service.register_window(facts("w1"), EventBuilder())
            job_id = await first_job_id(database)
            await wait_until(lambda: is_done(database, job_id))

    assert [name for name, _ in calls] == ["generate", "review", "index", "activate"]


async def test_dispatcher_runs_the_whole_chain(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        job_id = await register_one(database)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())
        runtime = MemoryRuntime(store, service, MemoryConfig(_env_file=None), AsyncMock(), AsyncMock())
        calls: list[tuple[str, dict]] = []
        stage = recording_stage(calls)

        async with runtime.build_dispatcher(
            {MemoryTaskKind.EXTRACT_EVENTS: RecordingGenerator(generate=stage, review=stage, index=stage, activate=stage)},
            polling_interval=0.01,
        ):
            await wait_until(lambda: is_done(database, job_id))
        row = await read_job(database, job_id)

    assert [name for name, _ in calls] == ["generate", "review", "index", "activate"]
    # 后一段读到的是前一段留下的数据：一次领取走完整条链。
    assert calls[0][1]["cards"] is None
    assert calls[1][1]["cards"] == []
    assert row.state == Phase.DONE.value
    assert row.result_json["progress"]["cards"] == []


async def test_missing_handlers_prevent_dispatch_before_claim(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        job_id = await register_one(database)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())
        runtime = MemoryRuntime(store, service, MemoryConfig(_env_file=None), AsyncMock(), AsyncMock())
        calls: list[tuple[str, dict]] = []

        generator = RecordingGenerator(generate=recording_stage(calls), index=None)
        with pytest.raises(ValueError, match="extract_events.*index, activate"):
            async with runtime.build_dispatcher(
                {MemoryTaskKind.EXTRACT_EVENTS: generator}, polling_interval=0.01,
            ):
                pytest.fail("阶段不完整时不能启动派发器")
        row = await read_job(database, job_id)

    assert calls == []
    assert row.stage == "generate"
    assert row.state == Phase.READY.value
    assert row.attempt == 0
    assert row.failure_count == 0
    assert row.failure_json is None


async def test_a_failed_stage_is_scheduled_for_retry(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        job_id = await register_one(database)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())
        runtime = MemoryRuntime(store, service, MemoryConfig(_env_file=None), AsyncMock(), AsyncMock())

        async def failing(job_context):
            raise RuntimeError("模型超时")

        async with runtime.build_dispatcher(
            {MemoryTaskKind.EXTRACT_EVENTS: RecordingGenerator(
                generate=failing, review=AsyncMock(), index=AsyncMock(), activate=AsyncMock(),
            )}, polling_interval=0.01,
        ):
            await wait_until(lambda: has_failed(database, job_id))
        row = await read_job(database, job_id)

    assert row.state == Phase.READY.value
    assert row.failure_count == 1
    assert row.available_at > row.updated_at
    failure = JobFailure.from_json(row.failure_json)
    assert failure.kind == "extract_events" and failure.stage == "generate"
    assert failure.attempt == row.attempt
    assert failure.error == "RuntimeError" and not failure.is_permanent
    assert "模型超时" not in failure.detail


async def test_a_permanent_failure_stops_the_chain(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        job_id = await register_one(database)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())
        runtime = MemoryRuntime(store, service, MemoryConfig(_env_file=None), AsyncMock(), AsyncMock())

        async def refusing(job_context):
            raise PermanentFailure("来源已变")

        async with runtime.build_dispatcher(
            {MemoryTaskKind.EXTRACT_EVENTS: RecordingGenerator(
                generate=refusing, review=AsyncMock(), index=AsyncMock(), activate=AsyncMock(),
            )}, polling_interval=0.01,
        ):
            await wait_until(lambda: has_stopped(database, job_id))
        row = await read_job(database, job_id)

    assert row.state == Phase.FAILED.value
    assert row.stage == "generate"
    assert row.failure_json["error"] == "PermanentFailure"


async def test_a_lost_lease_discards_the_stage_result(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_processing, "BACKGROUND_LEASE", Lease(60.0, heartbeat=0.01))
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        job_id = await register_one(database)
        claimed = await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))

        async def overtaken(job_context):
            job = job_context.job
            # 模拟别人接手：任务回到待领、代次加一。
            async with database.transaction() as session:
                await session.execute(
                    update(MemoryJobRow)
                    .where(MemoryJobRow.job_id == job.job_id)
                    .values(state=Phase.READY.value, lease_until=None,
                            attempt=MemoryJobRow.attempt + 1)
                )
            await asyncio.sleep(0.1)
            return replace(job.progress, cards=())

        executor = MemoryJobExecutor(store, {MemoryTaskKind.EXTRACT_EVENTS: RecordingGenerator(generate=overtaken)})
        await executor.execute(claimed)
        row = await read_job(database, job_id)

    assert row.state == Phase.READY.value
    assert row.result_json["progress"]["cards"] is None
    assert row.failure_count == 0


async def test_call_numbers_are_local_to_each_claim_and_stage():
    """并发任务独立计数，切换阶段再返回时沿用原阶段的序号。"""
    job_id = "first"
    first = ClaimedMemoryJob(job_id, MemoryTaskKind.EXTRACT_EVENTS, "c", "w1", "generate", 1, EventJobProgress())
    other = ClaimedMemoryJob("other", MemoryTaskKind.EXTRACT_EVENTS, "c", "w2", "generate", 1, EventJobProgress())
    writer = AsyncMock()
    writer.write.return_value = LlmResponse("m", "{}", usage=LlmUsage(1, 2))
    append = AsyncMock(return_value=True)
    generator = RecordingGenerator(writer=writer, append_usage=append)
    job_context = MemoryJobExecutionContext(first)
    await asyncio.gather(
        generator.call_model(job_context, sample("生成")),
        generator.call_model(MemoryJobExecutionContext(other), sample("生成")),
    )
    job_context.job = replace(first, stage="review")
    await generator.call_model(job_context, sample("审核"))
    job_context.job = first
    await generator.call_model(job_context, sample("重新生成"))
    assert [(c.args[0], c.args[2]["stage"], c.args[2]["call_seq"]) for c in append.await_args_list] == [
        (job_id, first.stage, 1), ("other", first.stage, 1),
        (job_id, "review", 1), (job_id, first.stage, 2),
    ]
    writer.write.assert_awaited_with(sample("重新生成").build_messages())

    writer.write.return_value = LlmResponse("m", " ", usage=LlmUsage(12, 34))
    with pytest.raises(LlmOutputError):
        await generator.call_model(job_context, sample("空正文"))
    assert append.await_args.args[2]["output_tokens"] == 34
    assert append.await_args.args[2]["call_seq"] == 3
    # 同一快照可用于独立的执行，序号不写入快照。
    assert MemoryJobExecutionContext(first).next_call_seq() == 1
    assert first.stage == "generate"


async def test_usage_rejected_after_takeover_stops_stage(tmp_path):
    """模型返回时任务已被接手，旧执行器不再提交阶段或记录失败。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        job_id = await register_one(database)
        kinds = frozenset(MemoryTaskKind)
        first = await store.claim_memory_job(job_id, kinds)
        await store.reset_interrupted_memory_jobs()
        current = await store.claim_memory_job(job_id, kinds)
        client = Mock()
        client.generate = AsyncMock(return_value=LlmResponse("m", None))
        writer = LlmMemoryWriter(client, MemoryLlmConfig(model="m"))

        async def generate(job_context):
            await generator.call_model(job_context, sample("生成"))
            pytest.fail("旧代次不应取得正文")

        generator = RecordingGenerator(writer=writer, append_usage=store.append_memory_usage, generate=generate)
        executor = MemoryJobExecutor(store, {first.kind: generator})
        await executor.execute(first)
        row = await read_job(database, job_id)
        assert row.is_running_attempt(current.attempt)
        assert not row.result_json.get("usage")
        assert row.failure_count == 0


async def test_runtime_configures_and_closes_daily_client(tmp_path, monkeypatch):
    """模型参数从环境进入请求，运行时结束时释放复用的客户端。"""
    monkeypatch.setenv("RNA_V2_MEMORY_GENERATION_MODEL", "glm-5.3-flash")
    monkeypatch.setenv("RNA_V2_MEMORY_GENERATION_REASONING_EFFORT", "low")
    monkeypatch.setenv("RNA_V2_MEMORY_GENERATION_TEMPERATURE", "0.3")
    monkeypatch.setenv("RNA_V2_MEMORY_GENERATION_MAX_OUTPUT_TOKENS", "2048")
    client = Mock(close=AsyncMock())
    response = Mock(choices=[Mock(message=Mock(content="{}"), finish_reason="stop")], usage=None)
    create = AsyncMock(return_value=response)
    client.chat.completions.create = create
    constructor = Mock(return_value=client)
    monkeypatch.setattr("infrastructure.llm.client_factory.AsyncOpenAI", constructor)

    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with build_memory_runtime(
            database=database, config=MemoryConfig.from_env(),
            base_url="https://example.invalid", api_key=SecretStr("test"),
            read_window=AsyncMock(), read_profile=AsyncMock(), read_predecessor=AsyncMock(),
            list_pending_events=AsyncMock(), ensure_event=AsyncMock(), defer_event=AsyncMock(),
        ) as (_, runtime):
            constructor.assert_called_once()
            assert constructor.call_args.kwargs["base_url"] == "https://example.invalid"
            assert constructor.call_args.kwargs["max_retries"] == 0
            job_id = await register_one(database)
            job = await SQLiteMemoryStore(database).claim_memory_job(job_id, frozenset(MemoryTaskKind))
            job_context = MemoryJobExecutionContext(job)
            generator = RecordingGenerator(writer=runtime.generator_factory.generation_writer, append_usage=runtime.append_usage)
            assert await generator.call_model(job_context, sample("生成")) == "{}"
            assert await generator.call_model(job_context, sample("再次生成")) == "{}"
            entries = (await read_job(database, job_id)).result_json["usage"]
            assert [entry["call_seq"] for entry in entries] == [1, 2]
            assert all(entry["input_tokens"] is None and entry["output_tokens"] is None for entry in entries)
            client.close.assert_not_awaited()

    client.close.assert_awaited_once()
    constructor.assert_called_once()
    assert create.await_count == 2
    request = create.await_args.kwargs
    assert request["model"] == "glm-5.3-flash"
    assert request["reasoning_effort"] == "low"
    assert request["temperature"] == 0.3
    assert request["max_tokens"] == 2048


async def test_daily_review_uses_its_own_connection_and_low_effort(tmp_path, monkeypatch):
    monkeypatch.setenv("RNA_REVIEW_URL", "https://api.deepseek.com")
    monkeypatch.setenv("RNA_REVIEW_MODEL", "deepseek-flash")
    monkeypatch.setenv("RNA_REVIEW_API_KEY", "review-only")
    monkeypatch.setenv("RNA_V2_MEMORY_GENERATION_REASONING_EFFORT", "high")
    monkeypatch.delenv("RNA_REVIEW_REASONING_EFFORT", raising=False)
    generation, review = Mock(close=AsyncMock()), Mock(close=AsyncMock())
    constructor = Mock(side_effect=[generation, review])
    monkeypatch.setattr("infrastructure.llm.client_factory.AsyncOpenAI", constructor)
    review.chat.completions.create = AsyncMock(return_value=Mock(
        choices=[Mock(message=Mock(content="{}"), finish_reason="stop")], usage=None,
    ))
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with build_memory_runtime(
            database=database, config=MemoryConfig.from_env(),
            base_url="https://example.invalid", api_key=SecretStr("generation-only"),
            read_window=AsyncMock(), read_profile=AsyncMock(), read_predecessor=AsyncMock(),
            list_pending_events=AsyncMock(), ensure_event=AsyncMock(), defer_event=AsyncMock(),
        ) as (_, runtime):
            daily = runtime.generator_factory.build_daily_generator()
            await daily.review_writer.write(sample("审核").build_messages())
            assert constructor.call_args.kwargs["base_url"] == "https://api.deepseek.com"
            assert constructor.call_args.kwargs["api_key"] == "review-only"
            params = review.chat.completions.create.await_args.kwargs
            assert params["model"] == "deepseek-flash"
            assert params["reasoning_effort"] == "low"
            generation.chat.completions.create.assert_not_called()
    generation.close.assert_awaited_once()
    review.close.assert_awaited_once()


async def test_build_runtime_reclaims_interrupted_jobs(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        job_id = await register_one(database)
        await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))

        async with build_memory_runtime(
            base_url="https://example.invalid", api_key=SecretStr("test"),
            read_window=AsyncMock(), read_profile=AsyncMock(), read_predecessor=AsyncMock(),
            database=database, list_pending_events=AsyncMock(),
            ensure_event=AsyncMock(), defer_event=AsyncMock(),
            config=MemoryConfig(_env_file=None),
        ) as (service, runtime):
            row = await read_job(database, job_id)

    assert service is not None
    assert runtime is not None
    assert row.state == Phase.READY.value
    assert row.failure_count == 0


async def test_default_dispatcher_publishes_backlog_and_new_sealed_window(tmp_path):
    """启动扫描接手中断日记，后续封存通知可在下次扫描前触发发布。"""
    async with open_sqlite(tmp_path / "daily.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        old, new = facts("w1"), facts("w2")
        builder = DailyTaskBuilder()
        tasks = builder.build_tasks(old)
        await store.register_window_tasks(builder.registration_for(old), tasks)
        key = tasks[0].job_id
        assert await store.claim_memory_job(key, frozenset({MemoryTaskKind.CREATE_DAILY}))
        event_key = await register_one(database, "event-only")

        async def read_window(window_id, character_id):
            turns = tuple(replace(turn(f"t{i}", day=1), window_id=window_id) for i in (1, 2))
            return WindowSource("conv", turns, None)

        events = []
        pending = AsyncMock(side_effect=lambda limit: tuple(events))
        ensure = AsyncMock(side_effect=lambda event_id: events.clear())
        config = MemoryConfig(_env_file=None, registration_polling_interval=3600)
        async with build_memory_runtime(
            database=database, config=config, base_url="https://example.invalid", api_key=SecretStr("test"),
            read_window=read_window, read_predecessor=AsyncMock(),
            read_profile=AsyncMock(return_value=CharacterProfile("小雨", "阿风", "角色卡", "格式")),
            list_pending_events=pending, ensure_event=ensure, defer_event=AsyncMock(),
        ) as (_, runtime):
            def respond_generation(messages):
                payload = json.loads(messages[1].content)
                if "WINDOW_TURNS" in payload and "WINDOW_META" not in payload:
                    return LlmResponse("profile", json.dumps({"selection_notes": [], "candidates": []}))
                return LlmResponse("generate", output())

            generator_factory = runtime.generator_factory
            generator_factory.generation_writer = AsyncMock()
            generator_factory.daily_writer = generator_factory.generation_writer
            generator_factory.generation_writer.write.side_effect = respond_generation
            generator_factory.review_writer = AsyncMock()
            generator_factory.review_writer.write.return_value = review_response()
            async with runtime.build_dispatcher(polling_interval=3600), runtime.registration_polling_worker():
                await wait_until(lambda: is_done(database, key))
                await wait_until(lambda: pending.await_count > 0)
                events.append(WindowSealedEvent(new))
                runtime.notify_window_sealed()
                await wait_until(lambda: store.read_published_daily(new.character_id, new.attribution_dates[0]))
                # 日记登记后就能执行。封存确认还要等其他启用链登记完，二者没有固定先后。
                await wait_until(lambda: ensure.await_count > 0)
                ensure.assert_awaited_once()
                assert generator_factory.review_writer.write.await_count == 2
                event_job = await read_job(database, event_key)
                assert (event_job.job_type, event_job.state, event_job.attempt) == (
                    MemoryTaskKind.EXTRACT_EVENTS, Phase.READY, 0,
                )


async def test_one_dispatcher_routes_daily_and_events(tmp_path):
    """启动时统一扫描两类任务，各自走完所属生成器的阶段。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())
        runtime = MemoryRuntime(store, service, MemoryConfig(_env_file=None), AsyncMock(), AsyncMock())
        await service.register_window(facts("w1"), DailyTaskBuilder())
        await service.register_window(facts("w1"), EventBuilder())
        jobs = await read_jobs(database)
        assert len(jobs) == 2
        daily_calls, event_calls = [], []
        async def daily_stage(job_context):
            job = job_context.job
            daily_calls.append((job.stage, job.progress.to_json()))
            return generated_daily(job.progress) if job.stage == "generate" else job.progress

        event_stage = recording_stage(event_calls)

        class DailyGenerator(RecordingGenerator):
            def stages_for(self, kind):
                return self.stages if kind == MemoryTaskKind.CREATE_DAILY else {}

        async with runtime.build_dispatcher({
            MemoryTaskKind.CREATE_DAILY: DailyGenerator(
                generate=daily_stage, revise=daily_stage, review=daily_stage, publish=daily_stage,
            ),
            MemoryTaskKind.EXTRACT_EVENTS: RecordingGenerator(
                generate=event_stage, review=event_stage, index=event_stage, activate=event_stage,
            ),
        }, polling_interval=3600):
            for job in jobs:
                await wait_until(lambda: is_done(database, job.job_id))

    assert [name for name, _ in daily_calls] == ["generate", "review", "publish"]
    assert [name for name, _ in event_calls] == ["generate", "review", "index", "activate"]


async def test_source_skips_disabled_kind_even_for_stale_candidate(tmp_path):
    """禁用类型既不占扫描名额，也不能通过旧通知领取。"""
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        job_id = await register_one(database)
        candidate, = await store.scan_memory_jobs(frozenset({MemoryTaskKind.EXTRACT_EVENTS}), 1)
        source = memory_processing.MemoryJobSource(store, frozenset({MemoryTaskKind.CREATE_DAILY}))
        assert await source.scan(1) == []
        assert await source.claim(candidate) is None
        assert (await read_job(database, job_id)).state == Phase.READY


@pytest.mark.parametrize(("status", "code", "expected", "state"), [
    (401, "1000", PermanentFailure, Phase.FAILED),
    (429, "1302", TemporaryFailure, Phase.READY),
    (429, "1113", PermanentFailure, Phase.FAILED),
    (200, "length", LlmOutputError, Phase.READY),
])
async def test_model_failure_record(tmp_path, status, code, expected, state):
    """经 SDK 和厂商适配器验证错误分类、用量保存与租约释放。"""
    def respond(request):
        if status != 200:
            return httpx.Response(status, json={"error": {"code": code, "message": "private"}})
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "private"},
                         "finish_reason": code}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        })

    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        job_id = await register_one(database)
        job = await store.claim_memory_job(job_id, frozenset(MemoryTaskKind))
        async with AsyncOpenAI(
            base_url="https://proxy.invalid/v1", api_key="test", max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as sdk:
            writer = LlmMemoryWriter(LlmChatClient(sdk, ZhipuAdapter()), MemoryLlmConfig(model="m"))

            async def generate(job_context):
                await generator.call_model(job_context, sample("生成"))
                pytest.fail("失败响应不得进入下一阶段")

            generator = RecordingGenerator(
                writer=writer, append_usage=store.append_memory_usage, generate=generate,
            )
            with pytest.raises(expected):
                await MemoryJobExecutor(store, {job.kind: generator}).execute(job)
        row = await read_job(database, job_id)
        failure = JobFailure.from_json(row.failure_json)
        assert row.state == state.value and row.lease_until is None
        assert failure.is_permanent == (state == Phase.FAILED)
        assert (failure.stage, failure.attempt, failure.model) == (job.stage, job.attempt, "m")
        assert "private" not in str(row.failure_json)
        if status == 200:
            assert failure.error == "TruncatedOutput"
            assert row.result_json["usage"][0]["output_tokens"] == 3
        else:
            assert (failure.status_code, failure.provider_code) == (status, code)
