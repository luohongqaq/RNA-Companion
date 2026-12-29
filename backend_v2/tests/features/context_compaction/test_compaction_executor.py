"""验证摘要执行器在模型调用期间续租，以及失租后不发布结果。"""

import asyncio
import json
from unittest.mock import AsyncMock
from datetime import timedelta

import httpx
import pytest
from openai import AsyncOpenAI
from sqlalchemy import select, text, update

from contracts.conversation import MessageCommand, WindowSource
from features.context_compaction import compaction_processing
from features.context_compaction.compaction_processing import CompactionJobExecutor
from features.context_compaction.compaction_store_sqlite import SQLiteCompactionStore
from features.context_compaction.domain.job import ClaimedCompactionJob
from features.context_compaction.domain.summary import CompactionLlmConfig, GeneratedSummary, SummaryOutputError
from features.context_compaction.llm_writer import LlmCompactionWriter
from features.context_compaction.script.module_db_schema import COMPACTION_SCHEMA
from features.context_compaction.store.orm_models import CompactionJobRow, ContextSnapshotRow
from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from infrastructure.llm import LlmChatClient
from infrastructure.llm.providers import ZhipuAdapter
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.errors import PermanentFailure, TemporaryFailure
from shared.jobs import BACKGROUND_LEASE, JobFailure, Lease, Phase
from shared.llm import LlmResponse
from shared.llm_output import LlmOutputError


async def current_window(database, character_id: str) -> str:
    """开一条对话并取它的第一个窗口。"""
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation(character_id)).conversation
    await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
    )
    async with database.db_session() as session:
        return (await session.execute(text("SELECT window_id FROM windows"))).scalar_one()


async def read_job(database, job_id: str) -> CompactionJobRow:
    """读一行摘要任务。"""
    async with database.db_session() as session:
        return await session.get(CompactionJobRow, job_id)


async def snapshot_count(database) -> int:
    """数一下写了几份快照。"""
    async with database.db_session() as session:
        return len((await session.scalars(select(ContextSnapshotRow))).all())


def executable(store, compact, window_id: str, *, renew=None) -> CompactionJobExecutor:
    """用真实仓储和替身生成器拼一个执行器。"""

    async def load_source(current_id: str, through_turn_seq: int) -> WindowSource:
        return WindowSource(window_id, (), None)

    return CompactionJobExecutor(
        load_source,
        compact,
        store.publish_summary,
        store.fail_compaction_job,
        renew if renew is not None else store.renew_compaction_lease,
    )


async def prepare(
    database,
) -> tuple[SQLiteCompactionStore, str, str, ClaimedCompactionJob]:
    """建表、开一个窗口、登记并领取一条摘要任务。"""
    await SchemaMigrator(database).apply((CONVERSATION_SCHEMA, COMPACTION_SCHEMA))
    window_id = await current_window(database, "c1")
    store = SQLiteCompactionStore(database)
    job_id = await store.register_compaction_job(window_id, 2)
    claimed = await store.claim_compaction_job(job_id)
    return store, window_id, job_id, claimed


async def test_the_claim_covers_one_heartbeat_window(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        _, _, job_id, _ = await prepare(database)
        row = await read_job(database, job_id)

    # 租约只覆盖两次心跳之间，不覆盖整次模型调用。
    assert row.lease_until - row.updated_at == timedelta(seconds=BACKGROUND_LEASE.seconds)


async def test_a_slow_summary_keeps_the_lease_alive(tmp_path, monkeypatch):
    monkeypatch.setattr(compaction_processing, "BACKGROUND_LEASE", Lease(60.0, heartbeat=0.01))
    async with open_sqlite(tmp_path / "app.db") as database:
        store, window_id, job_id, claimed = await prepare(database)
        renewals = 0

        async def renew(current_id: str, retry_count: int) -> bool:
            nonlocal renewals
            renewals += 1
            return await store.renew_compaction_lease(current_id, retry_count)

        async def slow(source: WindowSource) -> GeneratedSummary:
            await asyncio.sleep(0.05)
            return GeneratedSummary("摘要正文", {}, "hash")

        await executable(store, slow, window_id, renew=renew).execute(claimed)
        row = await read_job(database, job_id)
        snapshots = await snapshot_count(database)

    assert renewals > 0
    assert row.state == Phase.DONE.value
    assert snapshots == 1


async def test_a_lost_lease_does_not_publish(tmp_path, monkeypatch):
    monkeypatch.setattr(compaction_processing, "BACKGROUND_LEASE", Lease(60.0, heartbeat=0.01))
    async with open_sqlite(tmp_path / "app.db") as database:
        store, window_id, job_id, claimed = await prepare(database)

        async def overtaken(current_id: str, retry_count: int) -> bool:
            # 模拟别人接手：任务回到待领，代次加一。
            async with database.transaction() as session:
                await session.execute(
                    update(CompactionJobRow)
                    .where(CompactionJobRow.job_id == current_id)
                    .values(
                        state=Phase.READY.value, lease_until=None,
                        retry_count=CompactionJobRow.retry_count + 1,
                    )
                )
            return False

        async def slow(source: WindowSource) -> GeneratedSummary:
            await asyncio.sleep(0.05)
            return GeneratedSummary("摘要正文", {}, "hash")

        await executable(store, slow, window_id, renew=overtaken).execute(claimed)
        row = await read_job(database, job_id)
        snapshots = await snapshot_count(database)

    assert row.state == Phase.READY.value
    assert snapshots == 0
    assert row.failure_json is None


async def test_a_failed_summary_is_recorded_for_retry(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        store, window_id, job_id, claimed = await prepare(database)

        async def broken(source: WindowSource) -> GeneratedSummary:
            raise RuntimeError("模型超时")

        with pytest.raises(RuntimeError):
            await executable(store, broken, window_id).execute(claimed)
        row = await read_job(database, job_id)

    assert row.state == Phase.READY.value
    assert row.failure_count == 1
    failure = JobFailure.from_json(row.failure_json)
    assert failure.error == "RuntimeError" and not failure.is_permanent
    assert "模型超时" not in failure.detail


async def test_a_permanent_failure_stops_retrying(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        store, window_id, job_id, claimed = await prepare(database)

        async def refusing(source: WindowSource) -> GeneratedSummary:
            raise PermanentFailure("来源已变")

        with pytest.raises(PermanentFailure):
            await executable(store, refusing, window_id).execute(claimed)
        row = await read_job(database, job_id)

    assert row.state == Phase.FAILED.value
    assert row.failure_json["error"] == "PermanentFailure"


@pytest.mark.parametrize(("status", "code", "expected", "state"), [
    (401, "1000", PermanentFailure, Phase.FAILED),
    (429, "1113", PermanentFailure, Phase.FAILED),
    (429, "1302", TemporaryFailure, Phase.READY),
    (200, "length", LlmOutputError, Phase.READY),
    (200, "stop", LlmOutputError, Phase.READY),
])
async def test_compaction_failure_record(tmp_path, status, code, expected, state):
    """请求和输出失败保留原始分类，由仓储决定是否重试。"""
    def respond(request):
        if status != 200:
            return httpx.Response(status, json={"error": {"code": code, "message": "private"}})
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": "m",
            "choices": [{"index": 0, "finish_reason": code, "message": {
                "role": "assistant", "content": "private" if code == "length" else " ",
            }}],
        })

    async with open_sqlite(tmp_path / "app.db") as database:
        store, window_id, job_id, claimed = await prepare(database)
        async with AsyncOpenAI(
            base_url="https://proxy.invalid/v1", api_key="test", max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as sdk:
            writer = LlmCompactionWriter(LlmChatClient(sdk, ZhipuAdapter()), CompactionLlmConfig("m"))

            async def compact(source):
                await writer.write("生成摘要", {})
                pytest.fail("错误响应不能发布")

            with pytest.raises(expected):
                await executable(store, compact, window_id).execute(claimed)
        row = await read_job(database, job_id)
        assert row.state == state.value and row.lease_until is None
        assert await snapshot_count(database) == 0
        failure = JobFailure.from_json(row.failure_json)
        assert (failure.kind, failure.stage, failure.attempt) == ("compaction", "summarize", claimed.retry_count)
        assert failure.is_permanent == (expected is PermanentFailure)
        assert failure.model == "m" and "private" not in str(row.failure_json)
        if status == 200:
            assert failure.error == ("TruncatedOutput" if code == "length" else "EmptyOutput")
        else:
            assert (failure.status_code, failure.provider_code) == (status, code)


async def test_invalid_summary_does_not_save_model_text(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        store, window_id, job_id, claimed = await prepare(database)

        async def invalid(source):
            raise SummaryOutputError("来源不合法：private")

        with pytest.raises(LlmOutputError):
            await executable(store, invalid, window_id).execute(claimed)
        row = await read_job(database, job_id)
        assert row.state == Phase.READY.value
        assert row.failure_json["error"] == "SummaryOutputError"
        assert "private" not in str(row.failure_json)


async def test_summary_request_preserves_parameters():
    client = AsyncMock(spec=LlmChatClient)
    client.generate.return_value = LlmResponse("m", '{"text":"摘要"}', "stop")
    writer = LlmCompactionWriter(client, CompactionLlmConfig(
        "m", timeout_seconds=12, temperature=0.3, max_output_tokens=512, reasoning_effort="low",
    ))
    assert await writer.write("压缩", {"内容": "你好"}) == '{"text":"摘要"}'
    client.generate.assert_awaited_once()
    request = client.generate.await_args.args[0]
    assert request.model == "m" and request.json_mode
    assert [message.role for message in request.messages] == ["system", "user"]
    assert request.messages[0].content == "压缩"
    assert json.loads(request.messages[1].content) == {"内容": "你好"}
    assert (request.timeout_seconds, request.temperature) == (12, 0.3)
    assert (request.max_output_tokens, request.reasoning_effort) == (512, "low")


async def test_cancelled_summary_does_not_record_failure(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        store, window_id, job_id, claimed = await prepare(database)
        client = AsyncMock(spec=LlmChatClient)
        client.generate.side_effect = asyncio.CancelledError
        writer = LlmCompactionWriter(client, CompactionLlmConfig("m"))

        async def compact(source):
            await writer.write("生成摘要", {})

        with pytest.raises(asyncio.CancelledError):
            await executable(store, compact, window_id).execute(claimed)
        row = await read_job(database, job_id)
        assert row.failure_count == 0 and row.failure_json is None
        assert await snapshot_count(database) == 0
