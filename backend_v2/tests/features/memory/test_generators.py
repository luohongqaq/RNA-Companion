"""验证三类生成器与共用处理链路，包括日记落库后的断点恢复。"""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from contracts.character import CharacterProfile
from contracts.conversation import WindowSource
from contracts.memory import MemorySourceChanged
from features.memory import migrate
from features.memory.domain.daily.document import DailyOutputError
from features.memory.domain.llm import MemoryLlmConfig
from features.memory.llm_writer import LlmMemoryWriter
from features.memory.domain.daily.progress import DailyRevisionRef
from features.memory.domain.event.progress import EventJobProgress
from features.memory.domain.topic.progress import TopicJobProgress
from features.memory.domain.job import ClaimedMemoryJob, MemoryTask, MemoryTaskKind, StageCommitResult
from features.memory.domain.registration import MemoryChain, MemoryRegistration, RegistrationStatus
from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.generation_input import GenerationInput
from features.memory.production.base import MissingMemoryStage
from features.memory.production.daily.generator import DailyGenerator
from features.memory.production.event.generator import EventGenerator
from features.memory.production.topic.generator import TopicGenerator
from features.memory.production.daily.input_processor import DailyInputProcessor
from features.memory.production.event.input_processor import EventInputProcessor
from features.memory.production.input_processor import MemoryInputProcessor
from features.memory.production.topic.input_processor import TopicInputProcessor
from features.memory.production.daily.output_parser import DailyOutputParser
from features.memory.production.event.output_parser import EventOutputParser
from features.memory.production.topic.output_parser import TopicOutputParser
from features.memory.memory_processing import MemoryJobExecutor
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.writer import MemoryWriter
from shared.llm import LlmResponse, LlmUsage
from shared.llm_output import LlmOutputError
from features.memory.store.orm_models import MemoryDailyRow, MemoryDocumentVersionRow, MemoryJobRow
from infrastructure.sqlite import open_sqlite
from shared.errors import PermanentFailure, StoredPayloadError, TemporaryFailure
from shared.jobs import JobFailure, Phase
from shared.time import BackendTime

from .test_daily_generation import fake_chat_client, FakeCompletions, base_daily, output, turn
from .test_memory_documents import daily_values, version_values
from .test_memory_job_input_resolver import make_inherited, make_summary


def window():
    return WindowSource("conv", (
        turn("t1", day=2), turn("t2"), turn("t3"), turn("t4", day=4),
    ), None)


def review_response(result="pass", revised_title=None):
    return LlmResponse("deepseek-flash", json.dumps({
        "review_result": result, "changes": [], "revised_title": revised_title,
        "issues": [] if result == "pass" else [{
            "description": "需要处理", "entry_id": "title", "type": "incorrect_fact",
            "severity": "critical" if result == "reject" else "major", "source_turn_ids": [1],
        }],
        "review_summary": "原文末尾截断" if result == "reject" else "已核对",
    }))


def multi_window_generator(store):
    """为每个窗口提供独立的跨日原文，使用真实取材和输出解析流程。"""
    async def read(key, character):
        assert character == "c1"
        turns = tuple(replace(turn(key + str(i), day=n), window_id=key)
                      for i, n in enumerate((2, 3, 3, 4), 1))
        return WindowSource("conv", turns, None)

    writer = AsyncMock(spec=MemoryWriter)
    writer.write.return_value = LlmResponse("m", output())
    return DailyGenerator(
        DailyInputProcessor(store, AsyncMock(), read, AsyncMock(
            return_value=CharacterProfile("小雨", "阿风", "角色卡", "格式"),
        )),
        DailyOutputParser(), AsyncMock(),
        writer=writer, append_usage=store.append_memory_usage,
    )


async def register_daily_window(store, key, hour):
    """按指定封存时间登记同一角色同一天的日记窗口。"""
    task = MemoryTask.create_daily(window_id=key, character_id="c1", memory_date=date(2026, 1, 3))
    await store.register_window_tasks(MemoryRegistration(
        key, MemoryChain.DAILY, "c1", sealed_at=datetime(2026, 1, 4, hour, tzinfo=timezone.utc),
    ), [task])
    return task.job_id


@pytest.mark.parametrize("invalid", ["invalid_json", "missing", "unknown_type", "minor_reject", "partial"])
async def test_bad_review_never_regenerates_or_publishes(tmp_path, invalid):
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CREATE_DAILY}))
        generator = multi_window_generator(store)
        raw = json.loads(review_response("reject").content)
        if invalid == "missing":
            del raw["review_result"]
        elif invalid == "unknown_type":
            raw["issues"][0]["type"] = "unknown"
        elif invalid == "minor_reject":
            raw["issues"][0]["severity"] = "minor"
        else:
            raw.update(review_result="revised", approved_daily={"title": "缺少正文"})
        content = "{" if invalid == "invalid_json" else json.dumps(raw)
        generator.review_writer.write.return_value = LlmResponse("deepseek-flash", content)
        with pytest.raises(DailyOutputError):
            await MemoryJobExecutor(store, {job.kind: generator}).execute(job)
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, key)
            assert (row.stage, row.state) == ("review", Phase.FAILED)
            assert row.failure_json["error"] == "LlmOutputAttemptsExhausted"
            assert row.result_json["progress"]["candidate"] is not None
            assert row.failure_count == 1 and row.lease_until is None
            assert [item["model"] for item in row.result_json["usage"]] == ["m"] + ["deepseek-flash"] * 3
        assert generator.review_writer.write.await_count == 3
        generator.writer.write.assert_awaited_once()


@pytest.mark.parametrize("reject_twice", [False, True])
async def test_daily_rejection_keeps_source_and_limits_revision(tmp_path, reject_twice):
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CREATE_DAILY}))
        generator = multi_window_generator(store)
        reviewer = generator.review_writer.write
        reviewer.return_value = review_response("reject")
        job_context = MemoryJobExecutionContext(job)
        for stage in ("generate", "review", "revise"):
            assert job_context.job.stage == stage
            if stage == "revise":
                generator.writer.write.return_value = LlmResponse("m", json.dumps({
                    "revised_title": "我记下的那天", "changes": [{"operation": "delete", "entry_id": "M1"}],
                }))
            progress = await generator.execute_stage(job_context)
            await store.complete_memory_stage(key, job.attempt, progress)
            async with database.db_session() as session:
                row = await session.get(MemoryJobRow, key)
                restored = job.kind.restore_progress(row.result_json)
                job_context.job = replace(job, progress=restored, stage=row.stage)
        assert job_context.job.stage == "review" and restored.revision_count == 1
        assert restored.review_summary is None and restored.review_issues == ()
        initial, retry = generator.writer.write.await_args_list
        assert retry.args[0] != initial.args[0]
        payload = json.loads(retry.args[0][1].content)
        assert payload["WINDOW_TURNS"] == json.loads(initial.args[0][1].content)["WINDOW_TURNS"]
        assert payload["PREVIOUS_DAILY"] == json.loads(reviewer.await_args.args[0][1].content)["CANDIDATE"]
        assert payload["REVIEW_SUMMARY"] == "原文末尾截断"
        assert payload["REVIEW_ISSUES"][0]["entry_id"] == "title"
        assert restored.candidate.title == "我记下的那天"
        assert len(restored.candidate.memorable_moments) == 1
        assert "CANDIDATE" not in payload
        if reject_twice:
            with pytest.raises(PermanentFailure):
                await generator.execute_stage(job_context)
        else:
            body = json.loads(reviewer.await_args.args[0][1].content)["CANDIDATE"]
            assert "memory_date" not in body and "source_window_ids" not in body
            raw = json.loads(review_response("revised", "修正后的标题").content)
            raw["issues"].append({**raw["issues"][0], "entry_id": "R1"})
            raw["changes"] = [
                {"operation": "delete", "entry_id": "M1"},
                {"operation": "replace", "entry_id": "R1",
                 "entry": {"text": "我想记住今天。", "source_turn_ids": [1]}},
            ]
            reviewer.return_value = LlmResponse("deepseek-flash", json.dumps(raw))
            revised = await generator.execute_stage(job_context)
            assert json.loads(reviewer.await_args.args[0][1].content)["CANDIDATE"]["title"] == "我记下的那天"
            assert body["reflections"][0]["entry_id"] == "R1"
            assert revised.candidate.reflections[0].text == "我想记住今天。"
            assert revised.candidate.memorable_moments == restored.candidate.memorable_moments
            assert revised.candidate.title == "修正后的标题"
            assert revised.candidate.source_window_ids == ("w1",)
            assert revised.candidate.memory_date == job.daily_progress.memory_date
        assert generator.writer.write.await_count == reviewer.await_count == 2


@pytest.mark.parametrize("first_returns", [True, False])
async def test_daily_completion_is_shared_only_after_publication(tmp_path, first_returns):
    """两窗都退避时任一窗可先恢复，发布前不丢失重试机会。"""
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        day = date(2026, 1, 3)
        kinds = frozenset({MemoryTaskKind.CREATE_DAILY})
        jobs = {key: await register_daily_window(store, key, hour)
                for hour, key in enumerate(("z", "b", "c"))}
        generator = multi_window_generator(store)
        failure = JobFailure.from_exception(TemporaryFailure("审核暂时不可用"))
        for key in ("z", "b"):
            job = await store.claim_memory_job(jobs[key], kinds)
            progress = await generator.generate(MemoryJobExecutionContext(job))
            if key == "b":
                assert progress.candidate.source_window_ids == ("z", "b")
                assert len(progress.review_source.payload["WINDOW_TURNS"]) == 4
            await store.complete_memory_stage(job.job_id, job.attempt, progress)
            assert await store.fail_memory_job(job.job_id, job.attempt, failure)
            async with database.transaction() as session:
                row = await session.get(MemoryJobRow, job.job_id)
                row.available_at = BackendTime.now() + timedelta(hours=1)
        async with database.transaction() as session:
            for key in ("z", "b"):
                row = await session.get(MemoryJobRow, jobs[key])
                assert row.completed_by is None and row.state == Phase.READY
                if first_returns and key == "z":
                    row.available_at = BackendTime.now()
        assert await store.read_published_daily("c1", day) is None

        key = "z" if first_returns else "c"
        expected = ("z",) if first_returns else ("z", "b", "c")
        job = await store.claim_memory_job(jobs[key], kinds)
        if first_returns:
            assert job.stage == "review"
            progress = job.daily_progress
        else:
            progress = await generator.generate(MemoryJobExecutionContext(job))
            assert progress.candidate.source_window_ids == expected
            await store.complete_memory_stage(job.job_id, job.attempt, progress)
        for stage in ("review", "publish"):
            assert await store.complete_memory_stage(job.job_id, job.attempt, progress) is StageCommitResult.COMMITTED, stage
        base = await store.read_published_daily("c1", day)
        assert base.document.source_window_ids == expected
        async with database.transaction() as session:
            for window, job_id in jobs.items():
                row = await session.get(MemoryJobRow, job_id)
                assert row.completed_by == (job.job_id if window in expected else None)
            previous = await session.get(MemoryJobRow, jobs["b"])
            previous.available_at = BackendTime.now()
            if not first_returns:
                previous.result_json = {"schema_version": 999}
        retry = await store.claim_memory_job(jobs["b"], kinds)
        if first_returns:
            assert retry.stage == "generate" and retry.daily_progress.candidate is None
            assert await store.read_pending_daily_windows(retry.job_id) == ("b",)
        else:
            assert retry is None
            async with database.db_session() as session:
                row = await session.get(MemoryJobRow, jobs["b"])
                assert row.state == Phase.OBSOLETE and row.attempt == 1
                assert row.failure_json and row.completed_by == jobs["c"]


@pytest.mark.parametrize("emptied_by_review", [False, True])
async def test_empty_continuation_preserves_published_daily_and_reopens_from_generation(tmp_path, emptied_by_review):
    """续写清空正文时保留旧版本和待补写窗口，重开后重新取材。"""
    async with open_sqlite(tmp_path / "empty_continuation.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        kinds = frozenset({MemoryTaskKind.CREATE_DAILY})
        generator = multi_window_generator(store)
        generator.review_writer.write.return_value = review_response()
        executor = MemoryJobExecutor(store, {MemoryTaskKind.CREATE_DAILY: generator})

        first = await register_daily_window(store, "a", 1)
        await executor.execute(await store.claim_memory_job(first, kinds))
        day = date(2026, 1, 3)
        published = await store.read_published_daily("c1", day)
        assert published.document.has_entries()

        # 即使审核放行了只有标题的续写，也不能写入新版本或给窗口打勾。
        second = await register_daily_window(store, "b", 2)
        if emptied_by_review:
            generator.writer.write.return_value = LlmResponse("m", output(reflections=[]))
            generator.review_writer.write.return_value = LlmResponse("review", json.dumps({
                "review_result": "revised", "review_summary": "删除无依据的唯一条目",
                "issues": [{"entry_id": "M1", "type": "incorrect_fact", "severity": "major",
                            "description": "事实有误", "source_turn_ids": [1]}],
                "changes": [{"operation": "delete", "entry_id": "M1"}],
            }))
        else:
            generator.writer.write.return_value = LlmResponse("m", '{"title":"只有标题"}')
        with pytest.raises(PermanentFailure, match="清空"):
            await executor.execute(await store.claim_memory_job(second, kinds))
        assert await store.read_published_daily("c1", day) == published
        assert await store.read_pending_daily_windows(second) == ("b",)
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, second)
            assert (row.stage, row.state, row.completed_by) == ("publish", Phase.FAILED, None)
            assert row.failure_json["error"] == "EmptyDailyContinuation"

        assert await store.reopen_memory_job(second, "重新生成续写")
        resumed = await store.claim_memory_job(second, kinds)
        assert resumed.stage == "generate" and resumed.daily_progress.candidate is None
        generator.writer.write.return_value = LlmResponse("m", output())
        generator.review_writer.write.return_value = review_response()
        await executor.execute(resumed)
        updated = await store.read_published_daily("c1", day)
        assert updated.revision == published.revision + 1
        assert updated.document.source_window_ids == ("a", "b")


async def test_daily_publication_rejects_registration_after_generation(tmp_path):
    """审核期间补登旧窗时，拦下不完整候选并让旧窗先领取。"""
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        kinds = frozenset({MemoryTaskKind.CREATE_DAILY})
        current = await register_daily_window(store, "b", 1)
        job = await store.claim_memory_job(current, kinds)
        progress = await multi_window_generator(store).generate(MemoryJobExecutionContext(job))
        assert progress.candidate.source_window_ids == ("b",)
        assert await store.complete_memory_stage(current, job.attempt, progress) is StageCommitResult.COMMITTED

        earlier = await register_daily_window(store, "a", 0)
        assert await store.claim_memory_job(earlier, kinds) is None
        assert await store.complete_memory_stage(current, job.attempt, progress) is StageCommitResult.COMMITTED
        result = await store.complete_memory_stage(current, job.attempt, progress)
        assert result is StageCommitResult.SOURCE_CHANGED
        assert await store.read_published_daily("c1", date(2026, 1, 3)) is None
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, current)
            assert (row.stage, row.state, row.lease_until) == ("generate", Phase.READY, None)
            assert row.completed_by is None
            assert job.kind.restore_progress(row.result_json) == job.progress
            assert (await session.get(MemoryJobRow, earlier)).completed_by is None
        assert await store.read_pending_daily_windows(current) == ("a", "b")
        assert await store.claim_memory_job(current, kinds) is None
        assert await store.claim_memory_job(earlier, kinds) is not None


@pytest.mark.parametrize("permanent", [True, False])
async def test_daily_failed_window_cannot_reopen_after_publication(tmp_path, permanent):
    """永久失败或退避耗尽后仍可被补写，发布后保留失败记录并拒绝重开。"""
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        kinds = frozenset({MemoryTaskKind.CREATE_DAILY})
        earlier = await register_daily_window(store, "a", 0)
        current = await register_daily_window(store, "b", 1)
        error = PermanentFailure("配置错误") if permanent else TemporaryFailure("服务不可用")
        failure = JobFailure.from_exception(error)
        attempts = 1 if permanent else 9
        for attempt in range(1, attempts + 1):
            job = await store.claim_memory_job(earlier, kinds)
            retry = await store.fail_memory_job(earlier, job.attempt, failure)
            assert retry == (attempt < attempts)
            if retry:
                async with database.transaction() as session:
                    row = await session.get(MemoryJobRow, earlier)
                    row.available_at = BackendTime.now()

        job = await store.claim_memory_job(current, kinds)
        progress = await multi_window_generator(store).generate(MemoryJobExecutionContext(job))
        assert progress.candidate.source_window_ids == ("a", "b")
        for stage in ("generate", "review", "publish"):
            result = await store.complete_memory_stage(current, job.attempt, progress)
            assert result is StageCommitResult.COMMITTED, stage
        base = await store.read_published_daily("c1", date(2026, 1, 3))
        assert base.document.source_window_ids == ("a", "b")
        assert not await store.reopen_memory_job(earlier, "尝试重复补写")
        async with database.db_session() as session:
            first = await session.get(MemoryJobRow, earlier)
            second = await session.get(MemoryJobRow, current)
            assert (first.state, first.completed_by) == (Phase.FAILED, current)
            assert first.failure_count == first.attempt == attempts
            assert first.failure_json == failure.to_json()
            assert (second.state, second.completed_by) == (Phase.DONE, current)


async def test_daily_resume_local_feedback_keeps_prefix_and_usage(tmp_path):
    """整轮截断、局部错引、纠错断网后，恢复第三次请求且不再取材。"""
    async with open_sqlite(tmp_path / "resume.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        kinds = frozenset({MemoryTaskKind.CREATE_DAILY})
        first = await store.claim_memory_job(key, kinds)
        generator = multi_window_generator(store)
        invalid = output(reflections=[{"text": "错误", "source_turn_ids": [99]}])
        generator.writer.write.side_effect = [
            LlmResponse("m", "{", "length"),
            LlmResponse("m", invalid, usage=LlmUsage(120, 15, cache_hit_tokens=100, cache_miss_tokens=20)),
            TemporaryFailure("断网"),
        ]
        with pytest.raises(TemporaryFailure):
            await generator.generate(MemoryJobExecutionContext(first, store.save_llm_feedback))
        interrupted = generator.writer.write.await_args.args[0]
        assert [m.role for m in interrupted] == ["system", "user", "assistant", "user", "assistant", "user"]
        assert "INVALID_ENTRIES" in interrupted[-1].content
        await store.reset_interrupted_memory_jobs()
        resumed = await store.claim_memory_job(key, kinds)
        assert resumed.llm_call_progress.samples["0"][-1].feedback == interrupted[-1].content
        generator.input_processor.prepare_daily = AsyncMock(side_effect=AssertionError("不应重读窗口"))
        generator.writer.write.side_effect = [LlmResponse("m", json.dumps({"changes": [{
            "operation": "replace", "entry_id": "R1",
            "entry": {"text": "我记下了这件事。", "source_turn_ids": [2]},
        }]}))]
        progress = await generator.generate(MemoryJobExecutionContext(resumed, store.save_llm_feedback))
        assert generator.writer.write.await_args.args[0] == interrupted
        assert progress.candidate.reflections[0].text == "我记下了这件事。"
        assert await store.complete_memory_stage(key, resumed.attempt, progress) is StageCommitResult.COMMITTED
        async with database.db_session() as session:
            result = (await session.get(MemoryJobRow, key)).result_json
        assert "llm_call_progress" not in result
        assert [item["attempt"] for item in result["usage"]] == [first.attempt, first.attempt, resumed.attempt]
        assert result["usage"][1]["cache_hit_tokens"] == 100
        assert result["usage"][1]["cache_miss_tokens"] == 20


async def test_daily_usage_survives_invalid_json_and_retry(tmp_path):
    """解析失败仍保留用量，新代次独立计数。"""
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        task = MemoryTask.create_daily(window_id="w1", character_id="c1", memory_date=date(2026, 1, 3))
        await store.register_window_tasks(
            MemoryRegistration("w1", MemoryChain.DAILY, "c1", sealed_at=datetime(2026, 1, 4, tzinfo=timezone.utc)),
            [task],
        )
        completions = FakeCompletions(content="{")
        generator = DailyGenerator(
            DailyInputProcessor(
                store, AsyncMock(), AsyncMock(return_value=window()),
                AsyncMock(return_value=CharacterProfile("小雨", "阿风", "角色卡", "回复格式")),
            ),
            DailyOutputParser(), AsyncMock(),
            writer=LlmMemoryWriter(fake_chat_client(completions), MemoryLlmConfig(model="m")),
            append_usage=store.append_memory_usage,
        )
        kinds = frozenset({task.kind})
        first = await store.claim_memory_job(task.job_id, kinds)
        with pytest.raises(DailyOutputError):
            await generator.generate(MemoryJobExecutionContext(first))
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, task.job_id)
            assert row.result_json["usage"] == [{
                "attempt": first.attempt, "stage": "generate", "call_seq": seq,
                "model": "m", "input_tokens": 12, "output_tokens": 34,
            } for seq in (1, 2, 3)]

        await store.reset_interrupted_memory_jobs()
        retry = await store.claim_memory_job(task.job_id, kinds)
        completions.content = output()
        # 中断恢复不能刷新三次机会，只有人工重开才允许从头调用。
        with pytest.raises(DailyOutputError):
            await MemoryJobExecutor(store, {task.kind: generator}).execute(retry)
        assert await store.reopen_memory_job(task.job_id, "手动重试")
        retry = await store.claim_memory_job(task.job_id, kinds)
        assert retry.llm_call_progress is None
        progress = await generator.generate(MemoryJobExecutionContext(retry))
        assert await store.complete_memory_stage(task.job_id, retry.attempt, progress) is StageCommitResult.COMMITTED
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, task.job_id)
            assert [entry["attempt"] for entry in row.result_json["usage"]] == [first.attempt] * 3 + [retry.attempt]
            assert row.result_json["progress"]["candidate"] is not None


async def test_daily_reads_late_registration_between_claim_and_generation(tmp_path):
    """领取后补登更早的窗口，生成时仍应读到它。"""
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        day = date(2026, 1, 3)
        current = MemoryTask.create_daily(window_id="w1", character_id="c1", memory_date=day)
        earlier = MemoryTask.create_daily(window_id="w0", character_id="c1", memory_date=day)
        now = BackendTime.now()
        await store.register_window_tasks(
            MemoryRegistration("w1", MemoryChain.DAILY, "c1", sealed_at=now), [current],
        )
        job = await store.claim_memory_job(current.job_id, frozenset({current.kind}))
        await store.register_window_tasks(
            MemoryRegistration("w0", MemoryChain.DAILY, "c1", sealed_at=now - timedelta(hours=1)),
            [earlier],
        )
        source = WindowSource("conv", (replace(turn("prior"), window_id="w0"),), None)
        reader = AsyncMock(side_effect=[source, window()])
        processor = DailyInputProcessor(store, AsyncMock(), reader, AsyncMock())
        daily_input = await processor.prepare_daily(job)
        assert [call.args[0] for call in reader.await_args_list] == ["w0", "w1"]
        assert [t.turn_id for t in daily_input.window_context.current_turns] == ["prior", "t2", "t3"]


async def test_daily_resume_from_stored_candidate(tmp_path, monkeypatch):
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        task = MemoryTask.create_daily(
            window_id="w1", character_id="c1", memory_date=date(2026, 1, 3),
        )
        registration = MemoryRegistration(
            "w1", MemoryChain.DAILY, "c1", sealed_at=datetime(2026, 1, 4, tzinfo=timezone.utc),
        )
        assert await store.register_window_tasks(registration, [task]) is RegistrationStatus.CREATED
        candidate, = await store.scan_memory_jobs(frozenset({task.kind}), 1)
        read_pending = AsyncMock(wraps=store.read_pending_daily_windows)
        monkeypatch.setattr(store, "read_pending_daily_windows", read_pending)
        writer = AsyncMock(spec=MemoryWriter)
        writer.write.return_value = LlmResponse("m", output(), usage=LlmUsage(12, 34))
        read_window = AsyncMock(return_value=window())
        profile = CharacterProfile("小雨", "阿风", "渲染后的角色卡", "系统提示")
        read_profile = AsyncMock(return_value=profile)

        reviewer = AsyncMock(spec=MemoryWriter)
        reviewer.write.side_effect = PermanentFailure("审核暂停")
        generator = DailyGenerator(
            DailyInputProcessor(store, AsyncMock(), read_window, read_profile),
            DailyOutputParser(), reviewer,
            writer=writer, append_usage=store.append_memory_usage,
        )
        with pytest.raises(PermanentFailure):
            await MemoryJobExecutor(store, {task.kind: generator}).execute(
                await store.claim_memory_job(candidate.job_id, frozenset({task.kind})),
            )
        payload = json.loads(writer.write.await_args.args[0][1].content)
        assert payload["BASE_DAILY"] is None
        assert payload["CHARACTER_CONTEXT"] == {
            "name": "小雨", "user_appellation": "阿风", "card": "渲染后的角色卡",
        }
        assert "阿风" in writer.write.await_args.args[0][0].content
        assert len(payload["WINDOW_TURNS"]) == 2
        assert len(payload["EARLIER_DATE_TURNS"]) == 1
        assert payload["ALLOWED_SOURCE_TURN_IDS"] == [1, 2, 3]
        assert await store.reopen_memory_job(candidate.job_id, "恢复审核")
        read_pending.assert_awaited_once_with(candidate.job_id)
        read_pending.reset_mock()
        resumed = await store.claim_memory_job(candidate.job_id, frozenset({task.kind}))
        assert resumed.stage == "review"
        document = resumed.daily_progress.candidate
        assert document.collect_source_turn_ids() == {"t2", "t3"}
        original = resumed.daily_progress.build_review_input()
        assert json.loads(reviewer.write.await_args.args[0][1].content)["CANDIDATE"]["title"] == document.title
        assert original.payload == payload
        assert original.numbering.turn_ids == ("t2", "t3", "t1")
        assert original.candidate == document
        read_window.side_effect = AssertionError("审核不能重新取材")
        read_profile.side_effect = AssertionError("审核不能重读角色")

        async def review(messages):
            review_payload = json.loads(messages[1].content)
            assert review_payload["WINDOW_TURNS"] == original.payload["WINDOW_TURNS"]
            review_payload["WINDOW_TURNS"].clear()
            assert resumed.daily_progress.review_source.payload == payload
            return review_response()

        reviewer.write.side_effect = review
        await MemoryJobExecutor(store, {task.kind: generator}).execute(resumed)
        assert reviewer.write.await_count == 2
        assert (await store.read_published_daily("c1", document.memory_date)).document == document
        writer.write.assert_awaited_once()
        read_window.assert_awaited_once_with("w1", "c1")
        read_pending.assert_not_awaited()
        read_profile.assert_awaited_once_with("c1")
        async with database.db_session() as session:
            assert (await session.get(MemoryJobRow, candidate.job_id)).state == Phase.DONE


async def test_daily_continuation_uses_published_base_and_keeps_revision_internal(tmp_path):
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        base = base_daily()
        digest = base.content_hash()
        async with database.transaction() as session:
            session.add(MemoryDailyRow(**daily_values(title=base.title, content_hash=digest)))
            session.add(MemoryDocumentVersionRow(**version_values(
                document_json=base.to_json(), content_hash=digest,
            )))
        inherited = make_inherited(8)
        read_window = AsyncMock(return_value=replace(window(), inherited=inherited))
        read_summary = AsyncMock(return_value=make_summary())
        profile = AsyncMock(return_value=CharacterProfile("小雨", "阿风", "角色卡", "回复格式"))
        store = SQLiteMemoryStore(database)
        input_processor = DailyInputProcessor(store, read_summary, read_window, profile)
        writer = AsyncMock(spec=MemoryWriter)
        writer.write.return_value = LlmResponse("m", output(), usage=LlmUsage(12, 34))
        generator = DailyGenerator(
            input_processor, DailyOutputParser(), AsyncMock(),
            writer=writer, append_usage=AsyncMock(return_value=True),
        )
        task = MemoryTask.create_daily(window_id="w1", character_id="c1", memory_date=date(2026, 1, 3))
        await store.register_window_tasks(MemoryRegistration("w1", MemoryChain.DAILY, "c1"), [task])
        job = await store.claim_memory_job(task.job_id, frozenset({task.kind}))
        result = await generator.generate(MemoryJobExecutionContext(job))
        payload = json.loads(writer.write.await_args.args[0][1].content)
        assert payload["BASE_DAILY"]["title"] == base.title
        assert payload["BASE_DAILY"]["reflections"][0]["source_turn_ids"] == [8]
        assert "source_window_ids" not in payload["BASE_DAILY"]
        assert result.base_daily_ref == DailyRevisionRef("d1", 1, digest)
        assert result.candidate.source_window_ids == ("w0", "w1")
        stored = json.loads(json.dumps(result.to_json()))
        resumed = replace(job, stage="review", progress=job.kind.restore_progress(stored))
        assert resumed.progress == result
        assert job.daily_progress.candidate is None
        generator.review_writer.write.return_value = review_response()
        read_summary.side_effect = AssertionError("审核不能重查前驱摘要")
        await generator.execute_stage(MemoryJobExecutionContext(resumed))
        review_input = resumed.daily_progress.build_review_input()
        assert json.loads(generator.review_writer.write.await_args.args[0][1].content)["BASE_DAILY"] == payload["BASE_DAILY"]
        assert review_input.payload == payload
        assert review_input.payload["CONTINUATION_EPISODE_SUMMARY"] == "摘要正文"
        assert len(review_input.payload["INHERITED_CONTEXT"]["complete_turns"]) == 4
        assert review_input.numbering.turn_id(8) in base.collect_source_turn_ids()
        assert "message_ids" not in stored["review_source"]
        assert '"message":' not in generator.review_writer.write.await_args.args[0][1].content
        for invalid in (None, {**stored["review_source"], "turn_ids": ["other"]}):
            with pytest.raises(StoredPayloadError):
                broken = job.kind.restore_progress({**stored, "review_source": invalid})
                await generator.execute_stage(MemoryJobExecutionContext(replace(resumed, progress=broken)))
        generator.review_writer.write.assert_awaited_once()
        read_summary.assert_awaited_once_with("w0", None)
        read_window.return_value = None
        with pytest.raises(MemorySourceChanged):
            await generator.generate(MemoryJobExecutionContext(job))
        writer.write.assert_awaited_once()
        profile.assert_awaited_once()


@pytest.mark.parametrize("current", [
    None, {"document_id": "d2"}, {"current_revision": 2}, {"content_hash": "edited"},
])
async def test_daily_rejects_missing_or_mismatched_base(tmp_path, current):
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        task = MemoryTask.create_daily(
            window_id="w1", character_id="c1", memory_date=date(2026, 1, 3),
        )
        await store.register_window_tasks(MemoryRegistration("w1", MemoryChain.DAILY, "c1"), [task])
        job = await store.claim_memory_job(task.job_id, frozenset({task.kind}))
        progress = replace(job.daily_progress, base_daily_ref=DailyRevisionRef("d1", 1, "hash-1"))
        if current:
            async with database.transaction() as session:
                session.add(MemoryDailyRow(**daily_values(**current)))
        stale = await store.complete_memory_stage(job.job_id, job.attempt + 1, progress)
        assert stale is StageCommitResult.LEASE_LOST
        assert not await store.claim_memory_job(job.job_id, frozenset({task.kind}))
        result = await store.complete_memory_stage(job.job_id, job.attempt, progress)
        assert result is StageCommitResult.SOURCE_CHANGED
        retry = await store.claim_memory_job(job.job_id, frozenset({task.kind}))
        assert retry.stage == "generate" and retry.progress == job.progress


@pytest.mark.parametrize("existing", [False, True])
async def test_daily_reclaims_after_base_changes_during_generation_and_review(tmp_path, existing):
    """生成和审核期间的编辑都会使旧候选失效，重新领取后使用最新底稿。"""
    async with open_sqlite(tmp_path / "memory.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        task = MemoryTask.create_daily(
            window_id="w1", character_id="c1", memory_date=date(2026, 1, 3),
        )
        registration = MemoryRegistration(
            "w1", MemoryChain.DAILY, "c1", sealed_at=datetime(2026, 1, 4, tzinfo=timezone.utc),
        )
        await store.register_window_tasks(registration, [task])
        kinds = frozenset({task.kind})

        async def publish(title, revision):
            document = replace(base_daily(), title=title)
            digest = document.content_hash()
            async with database.transaction() as session:
                await session.merge(MemoryDailyRow(**daily_values(
                    title=title, current_revision=revision, content_hash=digest,
                )))
                session.add(MemoryDocumentVersionRow(**version_values(
                    revision=revision, document_json=document.to_json(), content_hash=digest,
                )))

        if existing:
            await publish("旧底稿", 1)
        revision = 2 if existing else 1
        writer = AsyncMock(spec=MemoryWriter)

        async def edit_while_generating(messages):
            payload = json.loads(messages[1].content)
            assert (payload["BASE_DAILY"] is not None) == existing
            await publish("用户编辑", revision)
            return LlmResponse("m", output(), usage=LlmUsage(12, 34))

        writer.write.side_effect = edit_while_generating
        generator = DailyGenerator(
            DailyInputProcessor(
                store, AsyncMock(), AsyncMock(return_value=window()),
                AsyncMock(return_value=CharacterProfile("小雨", "阿风", "角色卡", "回复格式")),
            ),
            DailyOutputParser(), AsyncMock(),
            writer=writer, append_usage=store.append_memory_usage,
        )
        first = await store.claim_memory_job(task.job_id, kinds)
        await MemoryJobExecutor(store, {task.kind: generator}).execute(first)
        generator.review_writer.write.assert_not_awaited()
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, task.job_id)
            assert (row.stage, row.state, row.lease_until) == ("generate", Phase.READY, None)
            assert row.failure_count == 0 and row.failure_json is None
            assert row.result_json["progress"] == first.progress.to_json()
            assert len(row.result_json["usage"]) == 1

        retry = await store.claim_memory_job(task.job_id, kinds)
        assert retry.attempt == first.attempt + 1
        writer.write.side_effect = None
        writer.write.return_value = LlmResponse("m", output(), usage=LlmUsage(12, 34))
        progress = await generator.generate(MemoryJobExecutionContext(retry))
        assert json.loads(writer.write.await_args.args[0][1].content)["BASE_DAILY"]["title"] == "用户编辑"
        assert progress.base_daily_ref.revision == revision
        result = await store.complete_memory_stage(task.job_id, retry.attempt, progress)
        assert result is StageCommitResult.COMMITTED
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, task.job_id)
            assert row.stage == "review"
            assert task.kind.restore_progress(row.result_json) == progress
            assert len(row.result_json["usage"]) == 2

        # 审核期间再次编辑，发布时拦下过期候选。
        await publish("审核期间的编辑", revision + 1)
        assert await store.complete_memory_stage(task.job_id, retry.attempt, progress) is StageCommitResult.COMMITTED
        result = await store.complete_memory_stage(task.job_id, retry.attempt, progress)
        assert result is StageCommitResult.SOURCE_CHANGED
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, task.job_id)
            assert (row.stage, row.state, row.lease_until) == ("generate", Phase.READY, None)
            assert row.completed_by is None
            assert task.kind.restore_progress(row.result_json) == first.progress
            assert len(row.result_json["usage"]) == 2
        fresh = await store.claim_memory_job(task.job_id, kinds)
        await generator.generate(MemoryJobExecutionContext(fresh))
        assert json.loads(writer.write.await_args.args[0][1].content)["BASE_DAILY"]["title"] == "审核期间的编辑"


async def test_event_extracts_single_day_and_validates_before_saving():
    writer = AsyncMock(spec=MemoryWriter)
    writer.write.return_value = LlmResponse("m", '{"selection_notes":[],"event_cards":[]}', usage=LlmUsage(12, 34))
    store = AsyncMock()
    store.read_pending_event_windows.return_value = ("w1",)
    store.read_same_day_event_cards.return_value = ()
    processor = EventInputProcessor(
        store, AsyncMock(return_value=None), AsyncMock(return_value=window()),
        AsyncMock(return_value=CharacterProfile("绊", "哥哥", "角色卡", "系统")),
    )
    generator = EventGenerator(
        processor, EventOutputParser(), AsyncMock(),
        writer=writer, review_writer=AsyncMock(), append_usage=store.append_memory_usage,
    )
    day = date(2026, 1, 3)
    job = ClaimedMemoryJob("j", MemoryTaskKind.EXTRACT_EVENTS, "c1", "w1", "generate", 1, EventJobProgress(acquire_date=day))
    progress = await generator.execute_stage(MemoryJobExecutionContext(job))
    assert len(progress.candidates) == 3 and progress.cards is None
    assert progress.acquire_date == day
    with pytest.raises(MemorySourceChanged):
        await generator.input_processor.assemble_window_context("other", window())
    with pytest.raises(MemorySourceChanged):
        await generator.input_processor.assemble_window_context("w1", window(), memory_date=date(2026, 1, 5))


async def test_topic_keeps_one_task_through_activation():
    from features.memory.domain.event.card import CardActor, CardEvent, CardState, EventCard
    from features.memory.domain.event.delta import EventDelta, EventDeltaKind
    from features.memory.domain.event.retrieval import StoredEventCardRecord

    day = date(2026, 8, 12)
    card = EventCard(
        card_id="a", character_id="c", name="陶艺体验课",
        events=(CardEvent(
            entry_id="e1", actor=CardActor.USER, statement="报名陶艺体验课",
            acquire_time=day, source_turn_ids=("t1",), evidence_quotes=("报了陶艺课",),
        ),),
    )
    store = AsyncMock()
    store.read_event_deltas_by_ids.return_value = (
        EventDelta("d1", "c", "a", day, "w", "ej1", None, 1, EventDeltaKind.CREATE, {}, datetime(2026, 8, 12, tzinfo=timezone.utc)),
        EventDelta("d2", "c", "a", day, "w", "ej2", 1, 1, EventDeltaKind.EVIDENCE_ONLY, {}, datetime(2026, 8, 12, tzinfo=timezone.utc)),
    )
    store.read_event_cards_by_ids.return_value = {
        "a": StoredEventCardRecord("a", "c", 1, card.content_hash(), CardState.STAGED, None, day, card),
    }
    processor = TopicInputProcessor(store, AsyncMock(return_value=CharacterProfile("绊", "哥哥", "角色卡", "系统")))
    writer = AsyncMock(spec=MemoryWriter)
    writer.write.return_value = LlmResponse("m", '{"applications":[],"pending_event_card_ids":[1]}', usage=LlmUsage(12, 34))
    generator = TopicGenerator(
        processor, TopicOutputParser(), AsyncMock(),
        writer=writer, review_writer=AsyncMock(), append_usage=AsyncMock(return_value=True),
    )
    batch = MemoryTaskKind.CONSOLIDATE_TOPIC
    assert tuple(generator.stages_for(batch)) == ("generate", "review", "segment", "index", "activate")
    selected = TopicJobProgress(delta_ids=("d1", "d2"), card_ids=("a",))
    result = await generator.execute_stage(
        MemoryJobExecutionContext(ClaimedMemoryJob("b", batch, "c", "w", "generate", 1, selected)),
    )
    assert result.delta_ids == ("d1", "d2") and result.card_ids == ("a",)
    assert result.pending_card_ids == ("a",) and result.review_source is not None and result.applications == ()
    generator.review_writer.write.return_value = LlmResponse("m", '{"decision":"pass","reason":"仅一天","changes":[]}')
    for stage in ("review", "segment", "index", "activate"):
        result = await generator.execute_stage(MemoryJobExecutionContext(
            ClaimedMemoryJob("b", batch, "c", "w", stage, 1, result),
        ))
        assert result.assessed_delta_ids == ("d1", "d2")
    generator.index_store.index_topics.assert_not_awaited()
    with pytest.raises(MissingMemoryStage):
        unsupported = ClaimedMemoryJob("b", batch, "c", "w", "draft", 1, TopicJobProgress())
        await generator.execute_stage(MemoryJobExecutionContext(unsupported))
    writer.write.assert_awaited_once()


def test_topic_rejects_wrong_batch_shape():
    with pytest.raises(LlmOutputError):
        TopicOutputParser.parse_topic('{"applications":[],"pending_event_card_ids":null}')
