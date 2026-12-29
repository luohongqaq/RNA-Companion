"""通过 HTTP 验证手动封存的契约。"""

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.main import create_app
from features.context_compaction.domain.summary import GeneratedSummary
from features.context_compaction.domain.policy import HandoffPolicy
from features.context_compaction import ContextCompactionService
from features.context_compaction import migrate as migrate_compaction
from features.context_compaction.compaction_store_sqlite import SQLiteCompactionStore
from features.conversation import ReplyJobSource, build_conversation_services, build_conversation_runtime
from features.conversation import migrate as migrate_conversation
from contracts.conversation import MessageCommand
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from contracts.reply import ReplyDraft
from infrastructure.sqlite import open_sqlite
from shared.time import BackendTime
from tests.support.app_container import stub_container
from tests.support.reply_inputs import CountingCounter
from tests.support.reply_service import adopt_draft


URL = "/api/v1/conversations"


async def prepare(database) -> tuple[str, str]:
    """建好一条对话和两轮完整对话，返回对话标识和当前窗口标识。

    Args:
        database: 已打开的业务库。

    Returns:
        对话标识和当前窗口标识。
    """

    await migrate_conversation(database)
    await migrate_compaction(database)
    services = build_conversation_services(database)
    conversation = (await services.conversations.open_conversation("c1")).conversation
    conversation_id = conversation.conversation_id
    for index in range(2):
        await services.messages.accept_message(
            conversation_id, MessageCommand(request_id=f"r{index}", content="在吗"),
        )
        jobs = SQLiteReplyJobStore(database)
        source = ReplyJobSource(jobs)
        claimed = await source.claim((await source.scan(10))[0])
        await adopt_draft(jobs, claimed, ReplyDraft(content="我在。"), BackendTime.now(), 10)
    async with database.db_session() as session:
        window_id = (
            await session.execute(text("SELECT window_id FROM windows WHERE status = 'current'"))
        ).scalar_one()
    return conversation_id, window_id


def client_for(database) -> AsyncClient:
    """构造一个带交接服务的客户端，不跑 lifespan。

    Args:
        database: 已迁移的业务库。

    Returns:
        指向该应用的异步客户端。
    """

    compaction = ContextCompactionService(
        None, None, CountingCounter(), HandoffPolicy(), store=SQLiteCompactionStore(database),
    )
    services, runtime = build_conversation_runtime(database)
    app = create_app()
    app.state.container = stub_container(
        conversation_services=services,
        handoff=runtime.build_handoff_service(compaction),
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_seal_blocks_input_until_cancelled(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        conversation_id, window_id = await prepare(database)
        async with client_for(database) as client:
            initial = await client.get(f"{URL}/{conversation_id}/seal")
            seal = await client.post(f"{URL}/{conversation_id}/seal", json={"request_id": "s1"})
            replay = await client.post(f"{URL}/{conversation_id}/seal", json={"request_id": "s1"})
            blocked = await client.post(
                f"{URL}/{conversation_id}/messages", json={"request_id": "m1", "content": "还能说吗"},
            )
            state = await client.get(f"{URL}/{conversation_id}/seal")
            cancelled = await client.post(
                f"{URL}/{conversation_id}/seal/cancel", json={"request_id": "s1"},
            )
            after = await client.get(f"{URL}/{conversation_id}/seal")
            repeated = await client.post(f"{URL}/{conversation_id}/seal/cancel", json={"request_id": "s1"})
            accepted = await client.post(
                f"{URL}/{conversation_id}/messages", json={"request_id": "m2", "content": "又能说了"},
            )

    assert initial.json() == {"seal": None}
    assert seal.status_code == 202
    assert set(seal.json()) == {
        "request_id", "conversation_id", "window_id", "target", "state", "through_turn_seq",
        "result_window_id", "result_conversation_id", "created_at", "finished_at",
    }
    assert seal.json()["state"] == "pending"
    assert seal.json()["window_id"] == window_id
    assert replay.status_code == 202
    assert replay.json() == seal.json()
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "seal_in_progress"
    assert state.json()["seal"] == seal.json()
    assert after.json()["seal"]["state"] == "cancelled"
    assert repeated.json() == {"cancelled": False, "request_id": None}
    assert cancelled.json() == {"cancelled": True, "request_id": "s1"}
    assert accepted.status_code == 202


async def test_unknown_conversation_returns_404(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await prepare(database)
        async with client_for(database) as client:
            missing = await client.post(f"{URL}/missing/seal", json={"request_id": "s1"})
            invalid = await client.post(f"{URL}/missing/seal", json={})

    assert missing.status_code == 404
    assert invalid.status_code == 422


async def test_seal_without_compaction_reports_unavailable(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate_conversation(database)
        app = create_app()
        app.state.container = stub_container(conversation_services=build_conversation_services(database))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"{URL}/anything/seal")

    assert response.status_code == 503


async def test_conversation_seal_opens_a_new_conversation(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        conversation_id, window_id = await prepare(database)
        store = SQLiteCompactionStore(database)
        job_id = await store.register_compaction_job(window_id, 2)
        claimed = await store.claim_compaction_job(job_id)
        await store.publish_summary(
            job_id, claimed.retry_count,
            GeneratedSummary("整窗摘要", {"summary": "整窗摘要"}, "hash"),
        )

        async with client_for(database) as client:
            seal = await client.post(
                f"{URL}/{conversation_id}/seal",
                json={"request_id": "s1", "target": "conversation"},
            )
            opened = await client.get(f"{URL}/{seal.json()['result_conversation_id']}")
            sealed = await client.post(
                f"{URL}/{conversation_id}/messages",
                json={"request_id": "m1", "content": "还能说吗"},
            )
            accepted = await client.post(
                f"{URL}/{seal.json()['result_conversation_id']}/messages",
                json={"request_id": "m2", "content": "新故事"},
            )
            invalid = await client.post(
                f"{URL}/{conversation_id}/seal",
                json={"request_id": "s2", "target": "window2"},
            )

    assert seal.status_code == 200
    assert seal.json()["target"] == "conversation"
    assert seal.json()["state"] == "done"
    assert opened.status_code == 200
    assert opened.json()["sealed_at"] is None
    assert sealed.status_code == 409
    assert sealed.json()["code"] == "conversation_sealed"
    assert accepted.status_code == 202
    assert invalid.status_code == 422