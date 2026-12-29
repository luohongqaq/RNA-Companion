"""验证正式日记与正式主题的只读服务、游标分页、角色隔离、证据过滤与 HTTP 路由。"""

from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from app.main import create_app
from contracts.memory import MemoryDocumentKind
from features.memory import build_memory_query_service, migrate
from features.memory.domain.daily.document import (
    DAILY_FORMAT_VERSION, DailyDocument, DailyMoment, DailyProfileFact, MomentKind, ProfileFactKind,
)
from features.memory.domain.event.card import CardActor
from features.memory.domain.topic.document import (
    TopicCurrentState, TopicDocument, TopicEntry, TopicEntryKind,
    TopicIdentity, TopicPlanResolution, TopicSegment,
)
from features.memory.store.orm_models import (
    MemoryDailyRow, MemoryDocumentVersionRow, MemoryTopicRow,
)
from infrastructure.sqlite import open_sqlite
from shared.errors import InvalidInputError, NotFoundError


async def _seed_daily(db, *, doc_id: str, char_id: str, day: date, title: str, rev: int, ts: datetime) -> None:
    doc = DailyDocument(
        memory_date=day,
        source_window_ids=("w-1",),
        title=title,
        memorable_moments=(DailyMoment(kind=MomentKind.MILESTONE, text="完成重放实验", source_turn_ids=("t-1",)),),
        profile_facts=(DailyProfileFact(
            kind=ProfileFactKind.PREFERENCE, text="偏好短指令",
            source_turn_ids=("t-1",), evidence_quotes=("短英文效果最好",),
        ),),
    )
    digest = doc.content_hash()
    async with db.transaction() as session:
        session.add(MemoryDailyRow(
            document_id=doc_id, character_id=char_id, memory_date=day, title=title,
            current_revision=rev, content_hash=digest, published_at=ts, created_at=ts, updated_at=ts,
        ))
        session.add(MemoryDocumentVersionRow(
            document_id=doc_id, revision=rev, kind="daily", parent_revision=None,
            content_hash=digest, document_json=doc.to_json(), format_version=DAILY_FORMAT_VERSION, created_at=ts,
        ))


async def _seed_topic(db, *, topic_id: str, char_id: str, name: str, rev: int, ts: datetime) -> None:
    e1 = TopicEntry(
        entry_id="e-old", kind=TopicEntryKind.EVENT, actor=CardActor.USER,
        statement="旧误记：备份 120 张", acquire_time=date(2026, 3, 20),
        source_turn_ids=("t-1",), evidence_quotes=("120张",),
    )
    e2 = TopicEntry(
        entry_id="e-new", kind=TopicEntryKind.EVENT, actor=CardActor.USER,
        statement="更正：实际备份 102 张", acquire_time=date(2026, 3, 21),
        source_turn_ids=("t-2",), evidence_quotes=("102张",), corrects_entry_id="e-old",
    )
    p1 = TopicEntry(
        entry_id="p-1", kind=TopicEntryKind.PLAN, actor=CardActor.USER,
        statement="计划补完标签", acquire_time=date(2026, 3, 21),
        target_time=date(2026, 4, 30), resolution=TopicPlanResolution.OPEN,
        source_turn_ids=("t-2",), evidence_quotes=("补标签",),
    )
    seg = TopicSegment(
        cut_end_date=None, segment_title="整理阶段", topic_identity="本段聚焦相册整理", current_state=None,
    )
    doc = TopicDocument(
        topic_id=topic_id, character_id=char_id, name=name,
        identity=TopicIdentity("个人相册整理项目", ("t-1",), ("整理相册",)),
        current_state=TopicCurrentState("已确认 102 张并计划补标签。", ("e-new", "p-1")),
        entries=(e1, e2, p1),
        segments=(seg,),
    )
    digest = doc.content_hash()
    async with db.transaction() as session:
        session.add(MemoryTopicRow(
            topic_id=topic_id, character_id=char_id, name=name,
            current_revision=rev, content_hash=digest, pool="hot",
            published_at=ts, created_at=ts, updated_at=ts,
        ))
        session.add(MemoryDocumentVersionRow(
            document_id=topic_id, revision=rev, kind="topic", parent_revision=None,
            content_hash=digest, document_json=doc.to_json(), format_version=doc.format_version, created_at=ts,
        ))


async def test_memory_query_service_pagination_isolation_and_public_projection(tmp_path):
    t0 = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
    async with open_sqlite(tmp_path / "query.db") as db:
        await migrate(db)
        await _seed_daily(db, doc_id="d1", char_id="c1", day=date(2026, 4, 1), title="第一天", rev=1, ts=t0)
        await _seed_daily(db, doc_id="d2", char_id="c1", day=date(2026, 4, 2), title="第二天", rev=2, ts=t0 + timedelta(hours=1))
        await _seed_daily(db, doc_id="d3", char_id="c1", day=date(2026, 4, 3), title="第三天", rev=1, ts=t0 + timedelta(hours=2))
        await _seed_daily(db, doc_id="d-other", char_id="c2", day=date(2026, 4, 4), title="他角色日记", rev=1, ts=t0 + timedelta(hours=3))

        # 同 updated_at 测试稳定游标排序。
        await _seed_topic(db, topic_id="t-a", char_id="c1", name="主题A", rev=2, ts=t0)
        await _seed_topic(db, topic_id="t-b", char_id="c1", name="主题B", rev=3, ts=t0)
        await _seed_topic(db, topic_id="t-c", char_id="c1", name="主题C", rev=1, ts=t0 + timedelta(minutes=5))
        await _seed_topic(db, topic_id="t-other", char_id="c2", name="他角色主题", rev=1, ts=t0 + timedelta(minutes=10))

        svc = build_memory_query_service(db)

        # 1. 日记按归属日倒序分页 + 角色隔离。
        p1 = await svc.list_daily_memories("c1", limit=2)
        assert [item.document_id for item in p1.items] == ["d3", "d2"]
        assert p1.next_cursor is not None
        p2 = await svc.list_daily_memories("c1", limit=2, cursor=p1.next_cursor)
        assert [item.document_id for item in p2.items] == ["d1"]
        assert p2.next_cursor is None

        # 2. 主题按 updated_at 倒序、同时间戳按 topic_id 倒序分页。
        tp1 = await svc.list_topic_memories("c1", limit=2)
        assert [item.document_id for item in tp1.items] == ["t-c", "t-b"]
        assert tp1.next_cursor is not None
        tp2 = await svc.list_topic_memories("c1", limit=2, cursor=tp1.next_cursor)
        assert [item.document_id for item in tp2.items] == ["t-a"]
        assert tp2.next_cursor is None

        # 3. 跨类型游标与损坏游标必须拦截。
        with pytest.raises(InvalidInputError):
            await svc.list_topic_memories("c1", cursor=p1.next_cursor)
        with pytest.raises(InvalidInputError):
            await svc.list_daily_memories("c1", cursor="not-a-valid-cursor")

        # 4. 详情返回强类型公开契约，且不含内部来源回合、证据原话与被更正的旧条目。
        daily_detail = await svc.get_daily_memory("c1", "d2")
        assert daily_detail.revision == 2
        assert not hasattr(daily_detail.document, "source_window_ids")
        fact = daily_detail.document.profile_facts[0]
        assert fact.text == "偏好短指令"
        assert not hasattr(fact, "source_turn_ids") and not hasattr(fact, "evidence_quotes")

        topic_detail = await svc.get_topic_memory("c1", "t-b")
        assert topic_detail.revision == 3
        assert [e.entry_id for e in topic_detail.document.entries] == ["e-new", "p-1"]
        assert all(not hasattr(e, "source_turn_ids") and not hasattr(e, "evidence_quotes") for e in topic_detail.document.entries)
        assert len(topic_detail.document.segments) == 1

        # 5. 版本号查询与角色隔离。
        assert await svc.get_memory_revision("c1", MemoryDocumentKind.DAILY, "d2") == 2
        assert await svc.get_memory_revision("c1", MemoryDocumentKind.TOPIC, "t-b") == 3
        with pytest.raises(NotFoundError):
            await svc.get_daily_memory("c1", "d-other")
        with pytest.raises(NotFoundError):
            await svc.get_memory_revision("c1", MemoryDocumentKind.TOPIC, "t-other")


async def test_memory_http_routes_work_even_when_production_disabled(tmp_path):
    t0 = datetime(2026, 4, 2, 8, 0, tzinfo=timezone.utc)
    app = create_app()
    async with open_sqlite(tmp_path / "http_query.db") as db:
        await migrate(db)
        await _seed_daily(db, doc_id="d1", char_id="c1", day=date(2026, 4, 2), title="HTTP测试日记", rev=4, ts=t0)
        await _seed_topic(db, topic_id="t1", char_id="c1", name="HTTP测试主题", rev=5, ts=t0)

        class _StubContainer:
            memory_production_service = None  # 模拟关闭记忆生产
            memory_query_service = build_memory_query_service(db)

        app.state.container = _StubContainer()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_daily_list = await client.get("/api/v1/memories/daily", params={"character_id": "c1", "limit": 10})
            assert r_daily_list.status_code == 200
            assert r_daily_list.json()["items"][0]["document_id"] == "d1"

            r_topic_list = await client.get("/api/v1/memories/topic", params={"character_id": "c1"})
            assert r_topic_list.status_code == 200
            assert r_topic_list.json()["items"][0]["document_id"] == "t1"

            r_daily_detail = await client.get("/api/v1/memories/daily/d1", params={"character_id": "c1"})
            assert r_daily_detail.status_code == 200
            assert r_daily_detail.json()["revision"] == 4
            assert r_daily_detail.json()["document"]["title"] == "HTTP测试日记"

            r_topic_detail = await client.get("/api/v1/memories/topic/t1", params={"character_id": "c1"})
            assert r_topic_detail.status_code == 200
            assert r_topic_detail.json()["revision"] == 5
            assert len(r_topic_detail.json()["document"]["entries"]) == 2

            r_rev = await client.get("/api/v1/memories/topic/t1/revision", params={"character_id": "c1"})
            assert r_rev.status_code == 200
            assert r_rev.json() == 5

            r_bad = await client.get("/api/v1/memories/daily", params={"character_id": "c1", "cursor": "bad"})
            assert r_bad.status_code == 422

            r_missing = await client.get("/api/v1/memories/daily/d1", params={"character_id": "c2"})
            assert r_missing.status_code == 404
