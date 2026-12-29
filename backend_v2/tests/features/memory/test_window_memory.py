"""验证封存窗口的状态、跨窗接管及人工重试。"""

from datetime import timedelta
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient

from app.main import create_app
from contracts.memory import WindowMemoryState
from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from features.memory import MemoryProductionService, migrate
from features.memory.domain.job import MemoryTaskKind
from features.memory.domain.topic.progress import TopicJobProgress
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import MemoryEventDeltaRow, MemoryJobRow
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.jobs import Phase
from shared.time import BackendTime
from tests.features.conversation.test_windows import seed_windows
from tests.support.app_container import stub_container
from .test_job_model import job_values
from .test_topic_job import _insert_delta


DAILY = MemoryTaskKind.CREATE_DAILY
EVENT = MemoryTaskKind.EXTRACT_EVENTS
TOPIC = MemoryTaskKind.CONSOLIDATE_TOPIC
ALL = frozenset(MemoryTaskKind)


def task(key, kind, **values):
    return MemoryJobRow(**job_values(job_id=key, job_type=kind, dedupe_key=key, **values))


async def test_window_status_and_retry_http(tmp_path):
    async with open_sqlite(tmp_path / "http.db") as db:
        await SchemaMigrator(db).apply((CONVERSATION_SCHEMA,))
        await migrate(db)
        conversations = build_conversation_services(db)
        conv = (await conversations.conversations.open_conversation("c1")).conversation
        await seed_windows(db, conv.conversation_id, (1,))
        window = f"{conv.conversation_id}-1"
        url = f"/api/v1/conversations/{conv.conversation_id}/windows/{window}/memory"
        app = create_app()
        app.state.container = stub_container(conversation_services=conversations, memory_production_service=None)
        store = SQLiteMemoryStore(db)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock())
        notified = []
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(url)).status_code == 503
            app.state.container.memory_production_service = service
            with service.bind_dispatcher(frozenset({DAILY}), notified.append):
                # 未登记任务时展示空状态，登记后才根据任务进度判断。
                assert (await client.get(url)).json() == {"state": "none"}
                assert (await client.post(url + "/retry")).json() == {"reopened": 0}
                assert not notified
                async with db.transaction() as session:
                    session.add_all([
                        task("covered", DAILY, window_id=window, state=Phase.FAILED, completed_by="later"),
                        task("retry", DAILY, window_id=window, state=Phase.FAILED, failure_count=4),
                        task("disabled", EVENT, window_id=window, state=Phase.FAILED),
                    ])
                assert (await client.get(url)).json() == {"state": "failed"}
                wrong = url.replace(conv.conversation_id, "other", 1)
                assert (await client.get(wrong)).status_code == 404
                assert (await client.post(wrong + "/retry")).status_code == 404
                assert (await client.post(url + "/retry")).json() == {"reopened": 1}
                assert (await client.post(url + "/retry")).json() == {"reopened": 0}
                assert [candidate.job_id for candidate in notified] == ["retry"]
                assert (await client.get(url)).json() == {"state": "processing"}
                async with db.transaction() as session:
                    row = await session.get(MemoryJobRow, "retry")
                    assert row.state == Phase.READY and row.failure_count == 0
                    row.state, row.completed_by = Phase.DONE, row.job_id
                assert (await client.get(url)).json() == {"state": "done"}
                assert (await client.post(url + "/retry")).json() == {"reopened": 0}


async def test_retry_both_chains_leaves_backoff_untouched(tmp_path):
    async with open_sqlite(tmp_path / "jobs.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        deadline = BackendTime.now() + timedelta(hours=1)
        async with db.transaction() as session:
            session.add_all([
                task("daily", DAILY, state=Phase.FAILED),
                task("event", EVENT, state=Phase.FAILED),
                task("waiting", EVENT, available_at=deadline),
                task("other", DAILY, state=Phase.FAILED, window_id="w2"),
            ])
        assert {job.job_id for job in await store.retry_failed_window("w1", ALL)} == {"daily", "event"}
        assert await store.read_window_status("w1", ALL) == WindowMemoryState.PROCESSING
        async with db.db_session() as session:
            assert (await session.get(MemoryJobRow, "waiting")).available_at == deadline
            assert (await session.get(MemoryJobRow, "other")).state == Phase.FAILED


async def test_topic_retry_follows_evidence_and_live_takeover(tmp_path):
    async with open_sqlite(tmp_path / "topic.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        snapshot = TOPIC.store_progress(TopicJobProgress(delta_ids=("shared",), card_ids=("a",)))
        async with db.transaction() as session:
            session.add_all([
                task("daily", DAILY, state=Phase.DONE, completed_by="daily"),
                task("events", EVENT, state=Phase.FAILED, completed_by="publisher"),
                task("profile", MemoryTaskKind.EXTRACT_PROFILE, state=Phase.DONE, completed_by="profile"),
                task("old", TOPIC, window_id="w2", state=Phase.FAILED, result_json=snapshot,
                     created_at=BackendTime.now() - timedelta(minutes=1)),
                task("other", TOPIC, state=Phase.FAILED, result_json=TOPIC.store_progress(
                    TopicJobProgress(delta_ids=("unrelated",), card_ids=("b",)))),
            ])
        for key in ("shared", "unrelated"):
            await _insert_delta(db, delta_id=key, character_id="c1", card_id="a" if key == "shared" else "b",
                                source_job_id="publisher", source_window_id="w2", created_at=BackendTime.now())
        assert await store.read_window_status("w1", ALL) == WindowMemoryState.DONE
        async with db.transaction() as session:
            (await session.get(MemoryEventDeltaRow, "shared")).changes_json = {"source_window_ids": ["w1", "w2"]}
        assert await store.read_window_status("w1", ALL) == WindowMemoryState.FAILED
        async with db.transaction() as session:
            session.add(task("new", TOPIC, state=Phase.RUNNING, result_json=snapshot))
        assert await store.read_window_status("w1", ALL) == WindowMemoryState.PROCESSING
        assert not await store.retry_failed_window("w1", ALL)
        async with db.transaction() as session:
            (await session.get(MemoryJobRow, "new")).state = Phase.FAILED
        assert [job.job_id for job in await store.retry_failed_window("w1", ALL)] == ["new"]
        assert not await store.retry_failed_window("w1", ALL)
        async with db.transaction() as session:
            (await session.get(MemoryEventDeltaRow, "shared")).settlement_state = "assessed"
        assert await store.read_window_status("w1", ALL) == WindowMemoryState.DONE
        assert not await store.retry_failed_window("w1", ALL)
