"""验证按角色目录快照版本稳定分页、跨版本隔离、跨角色拒读与按版本详情读取。"""

import base64
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import delete

from contracts.memory import MemoryDocumentKind, SnapshotListRequest, SnapshotUnavailableError
from features.memory import build_memory_snapshot_service, migrate
from features.memory.domain.daily.document import DailyDocument, DailyMoment, MomentKind
from features.memory.domain.event.card import CardActor, CardEvent, CardPlan, EventCard
from features.memory.domain.pagination import MemoryCursor, SnapshotCursor
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.domain.topic.document import (
    TopicCurrentState, TopicDocument, TopicEntry, TopicEntryKind, TopicIdentity,
)
from features.memory.store.orm_models import MemoryDocumentVersionRow
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from infrastructure.sqlite import open_sqlite
from shared.errors import InvalidInputError, NotFoundError


def test_existing_cursor_formats_remain_readable_but_are_not_interchangeable():
    ordinary = MemoryCursor(MemoryDocumentKind.DAILY)
    snapshot = SnapshotCursor(SnapshotMemoryType.DAILY, "c1", 0)
    ordinary_token = base64.urlsafe_b64encode(b'{"k":"daily","v":"2026-03-01","id":"A"}').decode()
    snapshot_token = base64.urlsafe_b64encode(
        b'{"c":"c1","sv":0,"k":"daily","q":":","v":"2026-03-01","id":"A"}'
    ).decode()
    assert ordinary.decode_date(ordinary_token) == snapshot.decode_date(snapshot_token) == (date(2026, 3, 1), "A")
    with pytest.raises(InvalidInputError):
        ordinary.decode_date(snapshot_token)
    with pytest.raises(InvalidInputError):
        snapshot.decode_date(ordinary_token)
    with pytest.raises(InvalidInputError):
        snapshot.decode_date("invalid!")


def _ts(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 3, 20, hour, minute, tzinfo=timezone.utc)


def _make_daily(memory_date: date, title: str) -> DailyDocument:
    return DailyDocument(
        memory_date=memory_date,
        title=title,
        source_window_ids=("w1",),
        memorable_moments=(DailyMoment(kind=MomentKind.RELATIONSHIP, text=f"{title}的瞬间", source_turn_ids=("t1",), evidence_quotes=("原话",)),),
    )


def _make_event(card_id: str, cid: str, name: str, acquire_date: date, *, corrected: bool = False) -> EventCard:
    events = [
        CardEvent(
            entry_id="e1", actor=CardActor.USER, statement="最初说去A地",
            acquire_time=acquire_date, source_turn_ids=("t1",), evidence_quotes=("去A",),
        ),
    ]
    if corrected:
        events.append(CardEvent(
            entry_id="e2", actor=CardActor.USER, statement="更正为去B地",
            acquire_time=acquire_date, source_turn_ids=("t2",), evidence_quotes=("其实去B",),
            corrects_entry_id="e1",
        ))
    plans = (
        CardPlan(
            entry_id="p1", actor=CardActor.USER, statement="下周出发",
            acquire_time=acquire_date, target_time=date(2026, 3, 28),
            source_turn_ids=("t1",), evidence_quotes=("下周出发",),
        ),
    )
    return EventCard(card_id=card_id, character_id=cid, name=name, events=tuple(events), plans=plans)


def _make_topic(topic_id: str, cid: str, name: str, state_text: str) -> TopicDocument:
    entry = TopicEntry(
        entry_id="te1", kind=TopicEntryKind.EVENT, actor=CardActor.USER,
        statement=f"{name}的进展", acquire_time=date(2026, 3, 10),
        source_turn_ids=("t1",), evidence_quotes=("原话",),
    )
    return TopicDocument(
        topic_id=topic_id,
        character_id=cid,
        name=name,
        identity=TopicIdentity(
            description=f"{name}主题身份",
            source_turn_ids=("t1",),
            evidence_quotes=("原话",),
        ),
        current_state=TopicCurrentState(text=state_text, source_entry_ids=("te1",)),
        entries=(entry,),
    )


async def _store_version(session, doc_id: str, rev: int, kind: str, doc, now: datetime) -> None:
    session.add(MemoryDocumentVersionRow(
        document_id=doc_id, revision=rev, kind=kind,
        parent_revision=rev - 1 if rev > 1 else None,
        content_hash=doc.content_hash(), document_json=doc.to_json(),
        format_version=1, created_at=now,
    ))


async def test_empty_character_snapshot_reads_cleanly(tmp_path):
    async with open_sqlite(tmp_path / "empty.db") as db:
        await migrate(db)
        service = build_memory_snapshot_service(db)

        ver = await service.get_snapshot_version("char-empty")
        assert ver.current_version == 0
        assert ver.oldest_available_version == 0

        assert (await service.list_snapshot_dailies("char-empty", 0)).items == ()
        assert (await service.list_snapshot_event_cards(SnapshotListRequest("char-empty", 0))).items == ()
        assert (await service.list_snapshot_topics("char-empty", 0)).items == ()

        with pytest.raises(NotFoundError):
            await service.get_snapshot_daily("char-empty", 0, "d1")
        with pytest.raises(SnapshotUnavailableError):
            await service.list_snapshot_topics("char-empty", 1)


async def test_pagination_stays_stable_across_mid_flight_publish_and_removal(tmp_path):
    async with open_sqlite(tmp_path / "stable.db") as db:
        await migrate(db)
        service = build_memory_snapshot_service(db)

        # v1: 2 篇日记, 2 张独立事件卡, 2 个主题
        d1_v1 = _make_daily(date(2026, 3, 10), "十号旧标题")
        d2_v1 = _make_daily(date(2026, 3, 12), "十二号日记")
        e1_v1 = _make_event("e1", "c1", "事件一旧名", date(2026, 3, 11), corrected=True)
        e2_v1 = _make_event("e2", "c1", "事件二", date(2026, 3, 12))
        t1_v1 = _make_topic("t1", "c1", "主题一旧名", "第一版现状")
        t2_v1 = _make_topic("t2", "c1", "主题二", "第二主题现状")

        async with db.transaction() as session:
            await _store_version(session, "d1", 1, "daily", d1_v1, _ts(8))
            await _store_version(session, "d2", 1, "daily", d2_v1, _ts(9))
            await _store_version(session, "e1", 1, "event", e1_v1, _ts(8))
            await _store_version(session, "e2", 1, "event", e2_v1, _ts(9))
            await _store_version(session, "t1", 1, "topic", t1_v1, _ts(8))
            await _store_version(session, "t2", 1, "topic", t2_v1, _ts(9))
            v1 = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "d1", 1, memory_date=date(2026, 3, 10), updated_at=_ts(8)),
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "d2", 1, memory_date=date(2026, 3, 12), updated_at=_ts(9)),
                MemorySnapshotChange(SnapshotMemoryType.EVENT, "e1", 1, memory_date=date(2026, 3, 11), updated_at=_ts(8)),
                MemorySnapshotChange(SnapshotMemoryType.EVENT, "e2", 1, memory_date=date(2026, 3, 12), updated_at=_ts(9)),
                MemorySnapshotChange(SnapshotMemoryType.TOPIC, "t1", 1, updated_at=_ts(8)),
                MemorySnapshotChange(SnapshotMemoryType.TOPIC, "t2", 1, updated_at=_ts(9)),
            ], _ts(9))
        assert v1 == 1

        # 首页翻出第 1 条（t2 更新时间更晚排第一，d2/e2 日期更晚排第一）
        p1_topic = await service.list_snapshot_topics("c1", 1, limit=1)
        assert [(i.document_id, i.title, i.revision) for i in p1_topic.items] == [("t2", "主题二", 1)]
        assert p1_topic.next_cursor is not None

        p1_event = await service.list_snapshot_event_cards(SnapshotListRequest("c1", 1, limit=1))
        assert [(i.document_id, i.title, i.revision) for i in p1_event.items] == [("e2", "事件二", 1)]
        assert p1_event.next_cursor is not None

        p1_daily = await service.list_snapshot_dailies("c1", 1, limit=1)
        assert [(i.document_id, i.title, i.revision) for i in p1_daily.items] == [("d2", "十二号日记", 1)]
        assert p1_daily.next_cursor is not None

        # v2: 翻页中途并发更新！
        # - t1 改名并升版到 v2（updated_at 变最新，顶到最前面）
        # - 新增 t3
        # - e1 并入 t1（不再是独立事件）
        # - d1 改标题并升版到 v2
        # - t2 被撤下
        d1_v2 = _make_daily(date(2026, 3, 10), "十号新标题")
        t1_v2 = _make_topic("t1", "c1", "主题一新名", "第二版现状")
        t3_v1 = _make_topic("t3", "c1", "主题三", "新主题")
        async with db.transaction() as session:
            await _store_version(session, "d1", 2, "daily", d1_v2, _ts(11))
            await _store_version(session, "t1", 2, "topic", t1_v2, _ts(11))
            await _store_version(session, "t3", 1, "topic", t3_v1, _ts(12))
            v2 = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "d1", 2, memory_date=date(2026, 3, 10), updated_at=_ts(11)),
                MemorySnapshotChange(SnapshotMemoryType.TOPIC, "t1", 2, updated_at=_ts(11)),
                MemorySnapshotChange(SnapshotMemoryType.TOPIC, "t3", 1, updated_at=_ts(12)),
                MemorySnapshotChange(SnapshotMemoryType.TOPIC, "t2", None),
                MemorySnapshotChange(
                    SnapshotMemoryType.EVENT, "e1", 1,
                    linked_topic_id="t1", memory_date=date(2026, 3, 11), updated_at=_ts(11),
                ),
            ], _ts(12))
        assert v2 == 2

        # v1 继续翻第 2 页：仍然拿到旧版 t1/e1/d1（且标题均为 v1 旧标题，不受 v2 改名/改序/并入/撤下影响）
        p2_topic = await service.list_snapshot_topics("c1", 1, limit=1, cursor=p1_topic.next_cursor)
        assert [(i.document_id, i.title, i.revision) for i in p2_topic.items] == [("t1", "主题一旧名", 1)]
        assert p2_topic.next_cursor is None

        p2_event = await service.list_snapshot_event_cards(SnapshotListRequest("c1", 1, limit=1, cursor=p1_event.next_cursor))
        assert [(i.document_id, i.title, i.revision) for i in p2_event.items] == [("e1", "事件一旧名", 1)]
        assert p2_event.next_cursor is None

        p2_daily = await service.list_snapshot_dailies("c1", 1, limit=1, cursor=p1_daily.next_cursor)
        assert [(i.document_id, i.title, i.revision) for i in p2_daily.items] == [("d1", "十号旧标题", 1)]
        assert p2_daily.next_cursor is None

        # v1 读详情：拿到 v1 旧正文；独立事件卡 e1 过滤掉了被更正的旧条目 e1，只剩 e2 和 p1
        t1_detail_v1 = await service.get_snapshot_topic("c1", 1, "t1")
        assert t1_detail_v1.revision == 1
        assert t1_detail_v1.document.current_state.text == "第一版现状"

        e1_detail_v1 = await service.get_snapshot_event_card("c1", 1, "e1")
        assert e1_detail_v1.revision == 1
        assert [e.entry_id for e in e1_detail_v1.document.entries] == ["e2", "p1"]

        # v2 读取：t3 排第一、t1@2 排第二、t2 已消失；e1 已并入主题不可作为独立事件读
        v2_topics = await service.list_snapshot_topics("c1", 2, limit=10)
        assert [(i.document_id, i.title, i.revision) for i in v2_topics.items] == [
            ("t3", "主题三", 1),
            ("t1", "主题一新名", 2),
        ]
        with pytest.raises(NotFoundError):
            await service.get_snapshot_event_card("c1", 2, "e1")
        with pytest.raises(NotFoundError):
            await service.get_snapshot_topic("c1", 2, "t2")


async def test_cursor_binding_cross_character_and_missing_version_rejection(tmp_path):
    async with open_sqlite(tmp_path / "guards.db") as db:
        await migrate(db)
        service = build_memory_snapshot_service(db)

        d1 = _make_daily(date(2026, 3, 10), "十号")
        d2 = _make_daily(date(2026, 3, 11), "十一号")
        async with db.transaction() as session:
            await _store_version(session, "d1", 1, "daily", d1, _ts(8))
            await _store_version(session, "d2", 1, "daily", d2, _ts(9))
            await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "d1", 1, memory_date=date(2026, 3, 10), updated_at=_ts(8)),
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "d2", 1, memory_date=date(2026, 3, 11), updated_at=_ts(9)),
            ], _ts(9))
            # v2 更新 d1，同时写入新版 d1@2
            d1_v2 = _make_daily(date(2026, 3, 10), "十号新版")
            await _store_version(session, "d1", 2, "daily", d1_v2, _ts(10))
            await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "d1", 2, memory_date=date(2026, 3, 10), updated_at=_ts(10)),
            ], _ts(10))

        page = await service.list_snapshot_dailies("c1", 1, limit=1)
        assert page.next_cursor is not None

        # 游标跨版本、跨日期条件、跨类型、跨角色均拒绝
        with pytest.raises(InvalidInputError):
            await service.list_snapshot_dailies("c1", 2, limit=1, cursor=page.next_cursor)
        with pytest.raises(InvalidInputError):
            await service.list_snapshot_dailies(
                "c1", 1, limit=1, cursor=page.next_cursor, start_date=date(2026, 3, 10),
            )
        with pytest.raises(InvalidInputError):
            await service.list_snapshot_event_cards(SnapshotListRequest("c1", 1, limit=1, cursor=page.next_cursor))
        with pytest.raises(InvalidInputError):
            await service.list_snapshot_dailies("c2", 1, limit=1, cursor=page.next_cursor)

        # 跨角色拒读（角色 c2 没有版本 1，报快照不可用；即使 c2 也有版本 1，读 c1 的 d1 报 NotFoundError）
        with pytest.raises(SnapshotUnavailableError):
            await service.get_snapshot_daily("c2", 1, "d1")
        async with db.transaction() as session:
            d_other = _make_daily(date(2026, 3, 10), "别人日记")
            await _store_version(session, "d-other", 1, "daily", d_other, _ts(8))
            await SnapshotUpdating(session).run("c2", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "d-other", 1, memory_date=date(2026, 3, 10), updated_at=_ts(8)),
            ], _ts(8))
        with pytest.raises(NotFoundError):
            await service.get_snapshot_daily("c2", 1, "d1")

        # 模拟历史正文 d1@1 缺失：绝不偷换 d1@2，明确报 SnapshotUnavailableError
        async with db.transaction() as session:
            await session.execute(
                delete(MemoryDocumentVersionRow).where(
                    MemoryDocumentVersionRow.document_id == "d1",
                    MemoryDocumentVersionRow.revision == 1,
                )
            )
        with pytest.raises(SnapshotUnavailableError):
            await service.get_snapshot_daily("c1", 1, "d1")
        # 而 v2 的 d1@2 仍正常可读
        assert (await service.get_snapshot_daily("c1", 2, "d1")).title == "十号新版"
