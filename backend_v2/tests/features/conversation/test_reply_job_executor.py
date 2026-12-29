"""验证执行者：生成、心跳续租、租约丢失时停下。"""

import asyncio
from unittest.mock import Mock
from datetime import datetime, timezone

import httpx
import pytest
from openai import AsyncOpenAI
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import features.conversation.reply_processing as reply_processing
from features.conversation import CONVERSATION_SCHEMA, ReplyJobSource, build_conversation_services
from contracts.conversation import MessageCommand
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from features.reply import ReplyWriter
from features.reply.domain.llm import ReplyLlmConfig, ReplyOutputError
from features.reply.llm_writer import LlmReplyWriter
from features.conversation.store.orm_models import ReplyJobRow
from features.conversation.conversation_store_sqlite import SQLiteConversationStore
from infrastructure.llm import LlmChatClient
from infrastructure.llm.providers import ZhipuAdapter
from features.reply.domain.reply_input import (
    CharacterMaterial,
    HistoryMessage,
    ReplyContext,
    ReplyContextTooLarge,
)
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.errors import TemporaryFailure
from shared.jobs import JobFailure, Lease
from shared.time import render_message_time
from tests.support.reply_inputs import CountingCounter, build_input_processor, character_material
from tests.support.reply_lease import BlockedStage
from tests.support.reply_service import build_executor


class FixedProducer(ReplyWriter):
    """立刻返回固定回复。"""

    def __init__(self, content="我在。") -> None:
        self.content = content
        self.requests = []

    async def write(self, request):
        """记下请求并返回草稿。
        """
        self.requests.append(request)
        return ReplyDraft.from_content(self.content)


class RawProducer(ReplyWriter):
    """返回带原文的草稿。"""

    async def write(self, request):
        """返回固定正文和它的原文。
        """

        return ReplyDraft("我在。", raw_output='{"response_zh": "我在。"}')


class BrokenProducer(ReplyWriter):
    """解析失败，但异常上带着模型原文。"""

    async def write(self, request):
        """抛一个带原文的输出错误。
        """

        error = ReplyOutputError("模型返回的不是合法 JSON。")
        error.raw_output = "不是 JSON"
        raise error


class FailingProducer(ReplyWriter):
    """生成时抛异常。"""

    async def write(self, request):
        """直接失败。
        """
        raise RuntimeError("模型超时")


class SlowProducer(ReplyWriter):
    """拖一段时间才返回，用来验证心跳。"""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.cancelled = False

    async def write(self, request):
        """睡一会儿再返回。
        """
        try:
            await asyncio.sleep(self.seconds)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return ReplyDraft.from_content("慢回复")


async def claim_one(database):
    """建对话、发消息、领取任务。

    Args:
        database: 已打开的业务库。

    Returns:
        (对话标识, 领到的任务)。
    """
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation("c1")).conversation
    await services.messages.accept_message(
        conversation.conversation_id, MessageCommand(request_id="r1", content="在吗"),
    )
    source = ReplyJobSource(SQLiteReplyJobStore(database))
    return conversation.conversation_id, await source.claim((await source.scan(10))[0])


async def message_roles(database):
    """读出当前所有消息的角色。

    Args:
        database: 已打开的业务库。

    Returns:
        角色列表，按写入顺序。
    """
    async with database.db_session() as session:
        return [
            row[0]
            for row in await session.execute(text("SELECT role FROM messages ORDER BY turn_id, message_seq"))
        ]


async def test_execute_writes_the_reply(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, claimed = await claim_one(database)
        writer = FixedProducer("我在，怎么了？")

        async def context(_conversation_id, _turn_id):
            return ReplyContext(history=(), current_input=(HistoryMessage("user", "在吗"),))

        executor = build_executor(
            SQLiteReplyJobStore(database), writer, build_input_processor(context=context),
        )
        await executor.execute(claimed)
        roles = await message_roles(database)

    assert roles == ["user", "character"]
    # 生成器拿到的是组装好的输入：材料、历史与计数都已经在里面。
    produced = writer.requests[0]
    assert produced.conversation_id == conversation_id
    assert produced.turn_id == claimed.turn_id
    assert produced.input_version == 1
    assert produced.material.character_name == "测试角色"
    assert [message.content for message in produced.history] == []
    assert [message.content for message in produced.current_input] == ["在吗"]
    assert produced.estimated_tokens > 0


async def test_execute_records_the_turn_tokens(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)

        # 计数由对话侧做：它读回合里的消息，不依赖回复侧的冻结输入格式。
        executor = build_executor(
            SQLiteReplyJobStore(database), FixedProducer("我在。"),
            counter=CountingCounter(),
        )
        await executor.execute(claimed)
        async with database.db_session() as session:
            tokens = (
                await session.execute(text("SELECT turn_token_count FROM turns"))
            ).scalar_one()
            rows = (
                await session.execute(text("SELECT role, content, created_at FROM messages"))
            ).all()

    # 用户那条"在吗" + 这条台词，按消息协议各计入开销，并带上下一轮历史里的时间前缀。
    with_messages = tuple(
        (
            "assistant" if role == "character" else role,
            render_message_time(datetime.fromisoformat(created_at)) + content,
        )
        for role, content, created_at in rows
    )
    counter = CountingCounter()
    assert tokens == counter.count_messages(with_messages)
    assert tokens > counter.count_messages((("user", "在吗"), ("assistant", "我在。")))


async def test_input_over_the_limit_settles_the_job_immediately(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        writer = FixedProducer("不该被调用")

        executor = build_executor(
            SQLiteReplyJobStore(database), writer, build_input_processor(limit_tokens=1),
        )
        # 输入超限重试也不会变小：直接收尾，不抛给调用方、也不排重试。
        await executor.execute(claimed)

        async with database.db_session() as session:
            job = (
                await session.execute(
                    text("SELECT state, failure_json FROM reply_jobs WHERE job_id = :j"),
                    {"j": claimed.job_id},
                )
            ).one()

    assert writer.requests == []
    assert job.state == "failed"
    assert "ReplyContextTooLarge" in job.failure_json


async def test_generation_stops_when_the_lease_is_taken_over(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_processing, "REPLY_LEASE", Lease(15.0, heartbeat=0.02))
    generation = BlockedStage()

    class WaitingProducer(ReplyWriter):
        async def write(self, request):
            await generation.wait()

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        executor = build_executor(SQLiteReplyJobStore(database), WaitingProducer())
        await generation.take_over(database, executor, claimed, "generate")
        assert await message_roles(database) == ["user"]


async def test_heartbeat_keeps_the_lease_alive(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_processing, "REPLY_LEASE", Lease(15.0, heartbeat=0.02))
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)

        # 生成期间租约被续过：采用成功后任务已 done、租约已释放，
        # 所以这里看 retry_count 没涨、消息写成功来反证"没被抢走"。
        await build_executor(SQLiteReplyJobStore(database), SlowProducer(0.15), build_input_processor()).execute(claimed)

        async with database.db_session() as session:
            state, retry_count = (
                await session.execute(
                    text("SELECT state, retry_count FROM reply_jobs WHERE job_id = :job_id"),
                    {"job_id": claimed.job_id},
                )
            ).one()
        roles = await message_roles(database)

    assert state == "done"
    assert retry_count == 1
    assert roles == ["user", "character"]


async def test_failure_schedules_a_retry_instead_of_failing(tmp_path):
    # 第一次失败还有重试机会：任务回到 ready，但推迟到以后，槽已经还回去了。
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        handler = build_executor(SQLiteReplyJobStore(database), FailingProducer(), build_input_processor())

        with pytest.raises(RuntimeError):
            await handler.execute(claimed)

        async with database.db_session() as session:
            state, failure_json, available_at = (
                await session.execute(
                    text(
                        "SELECT state, failure_json, available_at"
                        " FROM reply_jobs WHERE job_id = :job_id"
                    ),
                    {"job_id": claimed.job_id},
                )
            ).one()
        roles = await message_roles(database)

    assert state == "ready"
    assert "模型超时" not in failure_json
    assert "RuntimeError" in failure_json
    assert datetime.fromisoformat(available_at) > datetime.now(timezone.utc)
    assert roles == ["user"]

async def test_first_execution_freezes_the_input(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        executor = build_executor(
            SQLiteReplyJobStore(database), FixedProducer(), build_input_processor(),
        )

        await executor.execute(claimed)

        async with database.db_session() as session:
            frozen = await session.scalar(
                text("SELECT frozen_input FROM reply_jobs WHERE job_id = :j"),
                {"j": claimed.job_id},
            )

    # 冻结的提示词写进了任务行，内容就是组装出来的那份。
    assert frozen is not None
    assert "测试角色" in frozen


async def test_raw_output_is_recorded_with_the_reply(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)

        await build_executor(SQLiteReplyJobStore(database), RawProducer()).execute(claimed)

        async with database.db_session() as session:
            raw = await session.scalar(
                text("SELECT raw_output FROM reply_jobs WHERE job_id = :j"),
                {"j": claimed.job_id},
            )

    assert raw == '{"response_zh": "我在。"}'


async def test_failed_parse_still_keeps_the_raw_output(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)

        with pytest.raises(ReplyOutputError):
            await build_executor(SQLiteReplyJobStore(database), BrokenProducer()).execute(claimed)

        async with database.db_session() as session:
            raw = await session.scalar(
                text("SELECT raw_output FROM reply_jobs WHERE job_id = :j"),
                {"j": claimed.job_id},
            )

    assert raw == "不是 JSON"


class BrokenRawOutputStore(SQLiteReplyJobStore):
    """写原文就失败：原文是附件，不该影响主流程。"""

    async def record_raw_output(self, job_id, retry_count, raw, now):
        """直接失败。
        """
        raise RuntimeError("写原文失败")


class BrokenRenewStore(SQLiteReplyJobStore):
    """续租就失败：库抖一下不该把生成取消掉。

    Args:
        database: 已打开的业务库。
    """

    def __init__(self, database):
        super().__init__(database)
        self.renew_calls = 0

    async def renew_reply_lease(self, job_id, retry_count, now, lease_until):
        """记一次尝试后失败。
        """
        self.renew_calls += 1
        raise RuntimeError("续租失败")


async def test_failed_stage_update_rolls_back_generated_output(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)
        async with database.transaction() as session:
            await session.execute(text("""
                CREATE TRIGGER reject_adoption BEFORE UPDATE OF stage ON reply_jobs
                WHEN NEW.stage = 'adopt'
                BEGIN SELECT RAISE(ABORT, '拒绝推进阶段'); END
            """))
        with pytest.raises(IntegrityError, match="拒绝推进阶段"):
            await build_executor(store, FixedProducer("我在。"), build_input_processor()).execute(claimed)

        async with database.db_session() as session:
            result = await session.execute(
                text("SELECT state, stage, raw_output FROM reply_jobs WHERE job_id = :j"),
                {"j": claimed.job_id},
            )
            assert result.one() == ("ready", "generate", None)
        roles = await message_roles(database)

    assert roles == ["user"]


async def test_raw_output_failure_still_settles_the_failed_job(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = BrokenRawOutputStore(database)

        with pytest.raises(ReplyOutputError):
            await build_executor(store, BrokenProducer()).execute(claimed)

        async with database.db_session() as session:
            row = (
                await session.execute(
                    text("SELECT state, failure_json FROM reply_jobs WHERE job_id = :j"),
                    {"j": claimed.job_id},
                )
            ).one()

    # 收尾没有被写原文的失败挡住：任务回到待领，失败原因记的是真正的解析错误。
    assert row.state == "ready"
    assert "ReplyOutputError" in row.failure_json


async def test_lease_renewal_failure_does_not_cancel_the_generation(tmp_path, monkeypatch):
    monkeypatch.setattr(reply_processing, "REPLY_LEASE", Lease(15.0, heartbeat=0.02))
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = BrokenRenewStore(database)
        writer = SlowProducer(0.15)

        await build_executor(store, writer, build_input_processor()).execute(claimed)
        roles = await message_roles(database)

    assert store.renew_calls >= 1        # 心跳真的走到过续租
    assert writer.cancelled is False   # 生成没有被取消
    assert roles == ["user", "character"]


async def test_raw_output_is_ignored_after_the_job_is_obsolete(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)

        # 作废不改代次：只比代次的话，旧执行者还会往里写。
        async with database.transaction() as session:
            await session.execute(
                text("UPDATE reply_jobs SET state = 'obsolete' WHERE job_id = :j"),
                {"j": claimed.job_id},
            )
        await store.record_raw_output(
            claimed.job_id, claimed.retry_count, "不该落库", datetime.now(timezone.utc),
        )

        async with database.db_session() as session:
            raw = await session.scalar(
                text("SELECT raw_output FROM reply_jobs WHERE job_id = :j"),
                {"j": claimed.job_id},
            )

    assert raw is None


async def test_retry_reuses_the_frozen_input(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)

        # 第一次执行：冻结输入之后失败，任务回到待领。
        failing = FailingProducer()
        with pytest.raises(RuntimeError):
            await build_executor(store, failing, build_input_processor()).execute(claimed)
        async with database.transaction() as session:
            await session.execute(
                text("UPDATE reply_jobs SET available_at = :past WHERE job_id = :j"),
                {"past": datetime.now(timezone.utc).isoformat(), "j": claimed.job_id},
            )

        # 第二次执行：材料换成另一张卡，但生成器读到的应该还是冻结时的那一份。
        writer = FixedProducer()
        other = _material_with_card("另一张卡")
        executor = build_executor(
            store, writer, build_input_processor(material=_material_loader(other)),
        )
        source = ReplyJobSource(store)
        reclaimed = await source.claim((await source.scan(10))[0])
        await executor.execute(reclaimed)

    assert writer.requests[0].material.card == character_material().card
    assert "另一张卡" not in writer.requests[0].material.card


def _material_with_card(card: str) -> CharacterMaterial:
    """换一张角色卡的材料。

    Args:
        card: 新卡正文。

    Returns:
        材料。
    """

    base = character_material()
    return CharacterMaterial(
        character_name=base.character_name,
        user_appellation=base.user_appellation,
        card=card,
        system_prompt=base.system_prompt,
        poses=base.poses,
        expressions=base.expressions,
        default_pose=base.default_pose,
        default_expression=base.default_expression,
    )


def _material_loader(material: CharacterMaterial):
    """造一个固定返回这份材料的加载器。

    Args:
        material: 要返回的材料。

    Returns:
        异步加载器。
    """

    async def load(_conversation_id: str) -> CharacterMaterial:
        return material

    return load


async def test_freeze_is_skipped_when_the_lease_was_taken_over(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        _, claimed = await claim_one(database)
        store = SQLiteReplyJobStore(database)
        writer = FixedProducer()

        # 模拟被接管：领取代次前进，这次执行的冻结写不进去。
        async with database.transaction() as session:
            await session.execute(
                text("UPDATE reply_jobs SET retry_count = retry_count + 1 WHERE job_id = :j"),
                {"j": claimed.job_id},
            )
        await build_executor(store, writer, build_input_processor()).execute(claimed)

    assert writer.requests == []


@pytest.mark.parametrize(("status", "code", "terminal"), [
    (401, "1000", True),
    (429, "1113", True),
    (429, "1302", False),
    (200, "length", False),
    (200, "stop", False),
])
async def test_reply_failure_through_gateway(tmp_path, status, code, terminal):
    """验证一次领取推进到生成后，失败分类、原文和事件分别落到正确位置。"""
    def respond(request):
        if status != 200:
            return httpx.Response(status, json={"error": {"code": code, "message": "private"}})
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": "m",
            "choices": [{"index": 0, "finish_reason": code,
                         "message": {"role": "assistant", "content": "private"}}],
        })

    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        conversation_id, job = await claim_one(database)
        notifier = Mock()
        async with AsyncOpenAI(
            base_url="https://proxy.invalid/v1", api_key="test", max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as sdk:
            writer = LlmReplyWriter(LlmChatClient(sdk, ZhipuAdapter()), ReplyLlmConfig("m"))
            executor = build_executor(SQLiteReplyJobStore(database), writer, events=notifier)
            if terminal:
                await executor.execute(job)
            else:
                with pytest.raises(TemporaryFailure):
                    await executor.execute(job)
        async with database.db_session() as session:
            row = await session.get(ReplyJobRow, job.job_id)
            failure = JobFailure.from_json(row.failure_json)
            assert (failure.kind, failure.stage, failure.attempt) == ("reply", "generate", job.retry_count)
            assert failure.model == "m" and failure.is_permanent == terminal
            assert "private" not in str(row.failure_json)
            assert row.lease_until is None and row.state == ("failed" if terminal else "ready")
            if status == 200:
                assert row.raw_output == "private"
                assert failure.error == ("ReplyTruncatedError" if code == "length" else "ReplyOutputError")
            else:
                assert (failure.status_code, failure.provider_code) == (status, code)
        events = await SQLiteConversationStore(database).list_events(conversation_id, 0, 10)
        if terminal:
            notifier.publish.assert_called_once_with(conversation_id)
            assert [event.kind for event in events] == ["reply_failed"]
            assert "private" not in str(events[0].payload)
            assert "provider_code" not in events[0].payload
        else:
            notifier.publish.assert_not_called()
            assert not events
