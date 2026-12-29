"""端到端：POST 之后派发器领取、生成、采用，消息里出现角色回复。"""

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

from httpx import ASGITransport, AsyncClient

from app import main
from app.main import create_app
from tests.support.wait_until import wait_until
from features.conversation import CONVERSATION_SCHEMA, ReplyJobSource, build_conversation_services
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from features.reply import ReplyWriter
from infrastructure.jobs import JobRunner
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from tests.support.character_package import build_package
from tests.support.app_container import stub_container
from tests.support.reply_inputs import build_input_processor
from tests.support.reply_service import build_executor


class FixedProducer(ReplyWriter):
    """固定回复的测试生成器。"""

    def __init__(self, content: str) -> None:
        self.content = content
        self.requests = []

    async def write(self, request):
        """记下请求并返回固定草稿。
        """
        self.requests.append(request)
        return ReplyDraft.from_content(self.content)


async def test_post_flows_through_dispatch_to_a_character_reply(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        store = SQLiteReplyJobStore(database)
        writer = FixedProducer("我在，怎么了？")
        runner = JobRunner(
            ReplyJobSource(store), build_executor(store, writer, build_input_processor()), polling_interval=0.05,
        )
        await runner.start()
        try:
            app = create_app()
            app.state.container = stub_container(
                conversation_services=build_conversation_services(database, notify=runner.notify))
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                conversation = await client.post("/api/v1/conversations", json={"character_id": "c1"})
                conversation_id = conversation.json()["conversation_id"]
                url = f"/api/v1/conversations/{conversation_id}/messages"

                accepted = await client.post(url, json={"request_id": "r1", "content": "在吗"})

                async def has_reply() -> bool:
                    page = await client.get(url)
                    return any(item["role"] == "character" for item in page.json()["items"])

                await wait_until(has_reply)
                page = (await client.get(url)).json()
        finally:
            await runner.stop()

    assert [item["role"] for item in page["items"]] == ["user", "character"]
    assert page["items"][1]["content"] == "我在，怎么了？"
    assert writer.requests[0].turn_id == accepted.json()["turn_id"]
    assert writer.requests[0].input_version == 1


async def wait_for_character_reply(client, url, timeout=5.0):
    """等到消息里出现角色回复。

    Args:
        client: HTTP 客户端。
        url: 消息列表地址。
        timeout: 最长等待秒数。

    Returns:
        消息列表。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        page = (await client.get(url)).json()
        if any(item["role"] == "character" for item in page["items"]):
            return page
        await asyncio.sleep(0.05)
    raise AssertionError("没有等到角色回复")


async def test_stub_dispatcher_runs_inside_the_app(tmp_path, monkeypatch, settings):
    monkeypatch.setenv("RNA_V2_REPLY_STUB", "1")
    settings = settings.model_copy(update={"dispatch_polling_interval": 0.05})
    monkeypatch.setattr(main, "settings", settings)

    async with main.app.router.lifespan_context(main.app):
        assert isinstance(main.app.state.container.reply_job_runner, JobRunner)
        # 生成要读角色材料，所以这条链路需要一个真的登记过的角色。
        character = await main.app.state.container.character_service.create_character(
            build_package(tmp_path / "seed", "draft"))
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
            conversation = (
                await client.post(
                    "/api/v1/conversations", json={"character_id": character.character_id})
            ).json()
            cid = conversation["conversation_id"]
            url = f"/api/v1/conversations/{cid}/messages"
            await client.post(url, json={"request_id": "r1", "content": "在吗"})

            page = await wait_for_character_reply(client, url)
            events = (await client.get(f"/api/v1/conversations/{cid}/events")).json()

    assert [item["role"] for item in page["items"]] == ["user", "character"]
    assert page["items"][1]["content"] == "（占位回复）"
    assert [item["kind"] for item in events["items"]] == ["reply_completed"]
    assert not hasattr(main.app.state, "container")


async def test_without_stub_nothing_dispatches(settings, monkeypatch):
    # 这台机器上可能配了真实模型；这条用例要的是"两者都没有"的状态。
    monkeypatch.delenv("RNA_V2_REPLY_STUB", raising=False)
    monkeypatch.delenv("RNA_REPLY_API_KEY", raising=False)
    monkeypatch.setattr(main, "settings", settings)

    async with main.app.router.lifespan_context(main.app):
        assert main.app.state.container.reply_job_runner is None
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
            conversation = (await client.post("/api/v1/conversations", json={"character_id": "c1"})).json()
            cid = conversation["conversation_id"]
            await client.post(
                f"/api/v1/conversations/{cid}/messages", json={"request_id": "r1", "content": "在吗"},
            )
            # 没有派发器就不会有回复，不需要等：直接读就知道结果。
            page = (await client.get(f"/api/v1/conversations/{cid}/messages")).json()

    assert [item["role"] for item in page["items"]] == ["user"]


async def test_startup_reclaims_a_job_left_running(tmp_path, monkeypatch, settings):
    # 第一阶段只排任务、不生成：去掉真实模型的来源，任务就不会被做完。
    monkeypatch.delenv("RNA_REPLY_API_KEY", raising=False)
    monkeypatch.delenv("RNA_V2_REPLY_STUB", raising=False)
    monkeypatch.setattr(main, "settings", settings)

    # 第一次启动：登记角色、只收消息，留下一条 ready 任务
    async with main.app.router.lifespan_context(main.app):
        character = await main.app.state.container.character_service.create_character(
            build_package(tmp_path / "seed", "draft"))
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
            conversation = (
                await client.post(
                    "/api/v1/conversations", json={"character_id": character.character_id})
            ).json()
            conversation_id = conversation["conversation_id"]
            await client.post(
                f"/api/v1/conversations/{conversation_id}/messages",
                json={"request_id": "r1", "content": "在吗"},
            )

    # 模拟"上一个进程领走这条任务后崩了"：状态 running，租约还没到期
    future = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
    with closing(sqlite3.connect(settings.database_path)) as connection, connection:
        connection.execute(
            "UPDATE reply_jobs SET state='running', lease_until=?, retry_count=1", (future,),
        )

    # 第二次启动：拿到目录锁 → 收回执行中的任务 → 派发器接手
    monkeypatch.setenv("RNA_V2_REPLY_STUB", "1")
    second = settings.model_copy(update={"dispatch_polling_interval": 0.05})
    monkeypatch.setattr(main, "settings", second)
    async with main.app.router.lifespan_context(main.app):
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
            url = f"/api/v1/conversations/{conversation_id}/messages"
            page = await wait_for_character_reply(client, url)

    assert [item["role"] for item in page["items"]] == ["user", "character"]
