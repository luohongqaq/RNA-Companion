"""验证 09.2c：独立事件检索、主题时段目录、分段与日块翻阅及发生日兜底获知日。"""

from datetime import date, datetime, timezone

import pytest

from contracts.memory import DateFilterKind, KeywordSearchRequest, SnapshotListRequest, TopicTimelineDirection, TopicTimelineRequest
from features.memory import build_memory_snapshot_service, migrate
from features.memory.domain.event.card import CardActor, CardEvent, CardPlan, EventCard
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.domain.topic.document import (
    TopicCurrentState, TopicDocument, TopicEntry, TopicEntryKind,
    TopicIdentity, TopicPlanResolution, TopicSegment,
)
from features.memory.store.orm_models import MemoryDocumentVersionRow
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from infrastructure.sqlite import open_sqlite
from shared.errors import InvalidInputError


def _ts(hour: int) -> datetime:
    return datetime(2026, 3, 20, hour, 0, tzinfo=timezone.utc)


def _make_event_card(
    card_id: str,
    character_id: str,
    name: str,
    acquire_date: date,
    *,
    statement: str,
    occurrence_time: date | None = None,
    evidence_quote: str = "内部原话不应被检索",
) -> EventCard:
    return EventCard(
        card_id=card_id,
        character_id=character_id,
        name=name,
        events=(
            CardEvent(
                entry_id="e1",
                actor=CardActor.USER,
                statement=statement,
                acquire_time=acquire_date,
                occurrence_time=occurrence_time,
                source_turn_ids=("turn-1",),
                evidence_quotes=(evidence_quote,),
            ),
        ),
        plans=(
            CardPlan(
                entry_id="p1",
                actor=CardActor.USER,
                statement="后续再复查一次",
                acquire_time=acquire_date,
                target_time=date(2026, 3, 30),
                source_turn_ids=("turn-1",),
                evidence_quotes=("计划原话",),
            ),
        ),
    )


def _make_segmented_topic(topic_id: str, character_id: str) -> TopicDocument:
    entries = (
        TopicEntry(
            entry_id="te1", kind=TopicEntryKind.EVENT, actor=CardActor.USER,
            statement="确定考研目标院校", acquire_time=date(2026, 3, 2),
            occurrence_time=date(2026, 3, 1),
            source_turn_ids=("t1",), evidence_quotes=("定下院校",),
        ),
        TopicEntry(
            entry_id="te2", kind=TopicEntryKind.EVENT, actor=CardActor.USER,
            statement="担心解释不清调参依据", acquire_time=date(2026, 3, 10),
            source_turn_ids=("t2",), evidence_quotes=("怕说不清调参",),
        ),
        TopicEntry(
            entry_id="te3", kind=TopicEntryKind.EVENT, actor=CardActor.USER,
            statement="完成第一次模拟面试", acquire_time=date(2026, 3, 15),
            occurrence_time=date(2026, 3, 14),
            source_turn_ids=("t3",), evidence_quotes=("隐藏暗号原话",),
        ),
        TopicEntry(
            entry_id="te4", kind=TopicEntryKind.PLAN, actor=CardActor.USER,
            statement="整理自我介绍稿", acquire_time=date(2026, 3, 18),
            target_time=date(2026, 3, 22), resolution=TopicPlanResolution.OPEN,
            source_turn_ids=("t4",), evidence_quotes=("要改自我介绍",),
        ),
    )
    segments = (
        TopicSegment(
            cut_end_date=date(2026, 3, 10),
            segment_title="前期准备",
            topic_identity="确定方向和准备材料",
            current_state=TopicCurrentState(text="进入模拟面试前准备", source_entry_ids=("te2",)),
        ),
        TopicSegment(
            cut_end_date=None,
            segment_title="模拟面试",
            topic_identity="模拟面试与复盘",
            current_state=None,
        ),
    )
    return TopicDocument(
        topic_id=topic_id,
        character_id=character_id,
        name="面试准备",
        identity=TopicIdentity(
            description="2026 春季面试全过程",
            source_turn_ids=("t1",),
            evidence_quotes=("准备面试",),
        ),
        current_state=TopicCurrentState(text="已完成第一次模拟面试", source_entry_ids=("te3",)),
        entries=entries,
        segments=segments,
    )


async def test_topic_timeline_can_walk_from_directory_to_earliest_day_block(tmp_path):
    """验证主题按分段组织日块，能从目录入口一路向前翻到最早日块，并支持所在阶段与向后翻阅。"""
    async with open_sqlite(tmp_path / "topic_walk.db") as database:
        await migrate(database)
        service = build_memory_snapshot_service(database)

        topic = _make_segmented_topic("topic_interview", "character_01")
        async with database.transaction() as session:
            session.add(MemoryDocumentVersionRow(
                document_id=topic.topic_id, revision=1, kind="topic", parent_revision=None,
                content_hash=topic.content_hash(), document_json=topic.to_json(),
                format_version=1, created_at=_ts(10),
            ))
            version = await SnapshotUpdating(session).run("character_01", [
                MemorySnapshotChange(SnapshotMemoryType.TOPIC, topic.topic_id, 1, updated_at=_ts(10)),
            ], _ts(10))
        assert version == 1

        # 1. 从目录入口读最新 2 个日块（阶段 2）
        first_page = await service.read_snapshot_topic_timeline(TopicTimelineRequest(
            "character_01", version, "topic_interview", limit=2,
        ))
        assert [(b.acquire_date, b.segment_index, b.segment_title) for b in first_page.day_blocks] == [
            (date(2026, 3, 18), 2, "模拟面试"),
            (date(2026, 3, 15), 2, "模拟面试"),
        ]
        assert first_page.has_more is True
        assert first_page.next_offset == 2
        assert first_page.remaining_count == 2
        assert first_page.remaining_start_date == date(2026, 3, 2)
        assert first_page.remaining_end_date == date(2026, 3, 10)

        # 2. 目录续读保持无锚点，改变每页数量也能跨阶段读到最早日块。
        earlier_1 = await service.read_snapshot_topic_timeline(TopicTimelineRequest(
            "character_01", version, "topic_interview",
            offset=first_page.next_offset, limit=1,
        ))
        assert [(b.acquire_date, b.segment_index) for b in earlier_1.day_blocks] == [(date(2026, 3, 10), 1)]
        assert earlier_1.has_more is True

        earlier_2 = await service.read_snapshot_topic_timeline(TopicTimelineRequest(
            "character_01", version, "topic_interview",
            offset=earlier_1.next_offset, limit=1,
        ))
        assert [(b.acquire_date, b.segment_index) for b in earlier_2.day_blocks] == [(date(2026, 3, 2), 1)]
        assert earlier_2.has_more is False
        assert earlier_2.next_offset is None

        # 3. 从最早日块 03-02 不传方向 → 读整个阶段 1（03-02 和 03-10）
        stage_1 = await service.read_snapshot_topic_timeline(TopicTimelineRequest(
            "character_01", version, "topic_interview", anchor_date=date(2026, 3, 2),
        ))
        assert [b.acquire_date for b in stage_1.day_blocks] == [date(2026, 3, 2), date(2026, 3, 10)]

        # 4. 从阶段开头向后切换，跳过同阶段的 03-10。
        later = await service.read_snapshot_topic_timeline(TopicTimelineRequest(
            "character_01", version, "topic_interview",
            anchor_date=date(2026, 3, 2), direction=TopicTimelineDirection.AFTER, limit=5,
        ))
        assert [b.acquire_date for b in later.day_blocks] == [date(2026, 3, 15), date(2026, 3, 18)]
        assert later.has_more is False
        assert later.previous_segment.segment_title == "前期准备"
        assert later.next_segment is None
        assert stage_1.previous_segment is None
        assert stage_1.next_segment.description == "模拟面试与复盘"
        assert stage_1.next_segment.start_date == date(2026, 3, 15)
        assert stage_1.next_segment.end_date == date(2026, 3, 18)
        assert stage_1.next_segment.block_count == 2

        # 锚点固定在原命中日。当前阶段、上一阶段和下一阶段都能独立续读。
        for anchor_day, direction, expected_days in (
            (10, None, (2, 10)),
            (18, TopicTimelineDirection.BEFORE, (2, 10)),
            (2, TopicTimelineDirection.AFTER, (15, 18)),
        ):
            anchor_date = date(2026, 3, anchor_day)
            first = await service.read_snapshot_topic_timeline(TopicTimelineRequest(
                "character_01", version, topic.topic_id,
                anchor_date=anchor_date, direction=direction, limit=1,
            ))
            assert first.next_offset == 1
            assert first.remaining_count == 1
            assert first.remaining_start_date == first.remaining_end_date == date(2026, 3, expected_days[1])
            last = await service.read_snapshot_topic_timeline(TopicTimelineRequest(
                "character_01", version, topic.topic_id,
                anchor_date=anchor_date, direction=direction, offset=first.next_offset, limit=10,
            ))
            assert tuple(block.acquire_date.day for block in first.day_blocks + last.day_blocks) == expected_days
            assert last.next_offset is None
            assert last.remaining_count == 0
            assert last.next_segment == first.next_segment
            assert not last.has_more

        for anchor_day, direction in (
            (2, TopicTimelineDirection.BEFORE),
            (15, TopicTimelineDirection.AFTER),
            (3, None),
        ):
            empty = await service.read_snapshot_topic_timeline(TopicTimelineRequest(
                "character_01", version, topic.topic_id,
                anchor_date=date(2026, 3, anchor_day), direction=direction,
            ))
            assert empty.day_blocks == ()
            assert empty.next_offset is None

        for invalid_offset in (-1, True):
            with pytest.raises(InvalidInputError):
                await service.read_snapshot_topic_timeline(TopicTimelineRequest(
                    "character_01", version, topic.topic_id, offset=invalid_offset,
                ))

        # 5. 日块公开渲染不含内部原话和回合 ID
        rendered = first_page.day_blocks[1].render(topic.name)
        assert "完成第一次模拟面试" in rendered
        assert "隐藏暗号原话" not in rendered
        assert "t3" not in rendered

        with pytest.raises(InvalidInputError):
            await service.read_snapshot_topic_timeline(TopicTimelineRequest(
                "character_01", version, "topic_interview", direction=TopicTimelineDirection.BEFORE,
            ))


async def test_occurrence_fallback_to_acquire_and_linked_cards_stay_invisible(tmp_path):
    """验证发生日查不到自动兜底获知日、独立事件/主题字面检索排除内部证据，且已绑定卡和未发布增量不可见。"""
    async with open_sqlite(tmp_path / "fact_search.db") as database:
        await migrate(database)
        service = build_memory_snapshot_service(database)

        # 独立事件卡 C：获知日 03-12，发生日 03-10
        card_c = _make_event_card(
            "card_c", "character_01", "外接麦复测", date(2026, 3, 12),
            statement="使用外接麦克风复测收音成功", occurrence_time=date(2026, 3, 10),
            evidence_quote="私密证据词XYZ",
        )
        # 已绑定事件卡 B（并入 topic_interview），且写入一条未结算到快照的 rev=2 新正文
        card_b_v1 = _make_event_card(
            "card_b", "character_01", "已并入旧卡", date(2026, 3, 5),
            statement="旧卡内容",
        )
        card_b_v2_unpublished = _make_event_card(
            "card_b", "character_01", "未发布增量卡", date(2026, 3, 5),
            statement="未发布增量里的秘密新词",
        )
        topic = _make_segmented_topic("topic_interview", "character_01")

        async with database.transaction() as session:
            for doc_id, rev, kind, doc in (
                (card_c.card_id, 1, "event", card_c),
                (card_b_v1.card_id, 1, "event", card_b_v1),
                (card_b_v2_unpublished.card_id, 2, "event", card_b_v2_unpublished),
                (topic.topic_id, 1, "topic", topic),
            ):
                session.add(MemoryDocumentVersionRow(
                    document_id=doc_id, revision=rev, kind=kind,
                    parent_revision=rev - 1 if rev > 1 else None,
                    content_hash=doc.content_hash(), document_json=doc.to_json(),
                    format_version=1, created_at=_ts(10),
                ))
            version = await SnapshotUpdating(session).run("character_01", [
                MemorySnapshotChange(
                    SnapshotMemoryType.EVENT, card_c.card_id, 1,
                    memory_date=date(2026, 3, 12), updated_at=_ts(10),
                ),
                MemorySnapshotChange(
                    SnapshotMemoryType.EVENT, card_b_v1.card_id, 1,
                    linked_topic_id=topic.topic_id, memory_date=date(2026, 3, 5), updated_at=_ts(10),
                ),
                MemorySnapshotChange(SnapshotMemoryType.TOPIC, topic.topic_id, 1, updated_at=_ts(10)),
            ], _ts(10))
        assert version == 1

        # 1. 独立事件按发生日 03-10 精确命中 card_c，不触发兜底
        occ_hit = await service.search_snapshot_event_cards(KeywordSearchRequest(
            "character_01", version,
            start_date=date(2026, 3, 10), end_date=date(2026, 3, 10),
            date_basis=DateFilterKind.OCCURRENCE,
        ))
        assert [item.document_id for item in occ_hit.items] == ["card_c"]
        assert occ_hit.effective_date_basis is DateFilterKind.OCCURRENCE
        assert occ_hit.fallback_reason is None

        # 2. 独立事件按发生日 03-12 查不到 → 自动兜底按获知日命中 card_c，并明确返回原因
        occ_fallback = await service.search_snapshot_event_cards(KeywordSearchRequest(
            "character_01", version,
            start_date=date(2026, 3, 12), end_date=date(2026, 3, 12),
            date_basis=DateFilterKind.OCCURRENCE,
        ))
        assert [item.document_id for item in occ_fallback.items] == ["card_c"]
        assert occ_fallback.effective_date_basis is DateFilterKind.ACQUIRE
        assert occ_fallback.fallback_reason is not None

        # 3. 已绑定卡 card_b 与未发布增量均不可见；内部证据词 XYZ 搜不到
        all_events = await service.search_snapshot_event_cards(KeywordSearchRequest("character_01", version))
        assert [item.document_id for item in all_events.items] == ["card_c"]

        unpublished_search = await service.search_snapshot_event_cards(KeywordSearchRequest(
            "character_01", version, literal_terms=("秘密新词", "私密证据词XYZ"),
        ))
        assert unpublished_search.items == ()

        # 4. 主题时段概览：按发生日 03-10 无记录（te2 没填 occurrence_time）→ 自动兜底按获知日命中
        overview_fallback = await service.list_snapshot_topic_overviews(SnapshotListRequest(
            "character_01", version,
            start_date=date(2026, 3, 10), end_date=date(2026, 3, 10),
            date_basis=DateFilterKind.OCCURRENCE,
        ))
        assert len(overview_fallback.items) == 1
        assert overview_fallback.items[0].document_id == "topic_interview"
        assert overview_fallback.items[0].matched_block_count == 1
        assert overview_fallback.effective_date_basis is DateFilterKind.ACQUIRE
        assert overview_fallback.fallback_reason is not None

        # 5. 主题日块字面词检索：命中具体日块且不命中内部证据原话
        day_hits = await service.search_snapshot_topic_day_blocks(KeywordSearchRequest(
            "character_01", version, literal_terms=("调参", "自我介绍"), limit=1,
        ))
        assert [m.day_block.acquire_date for m in day_hits.items] == [date(2026, 3, 18)]
        assert day_hits.next_cursor is not None

        day_hits_2 = await service.search_snapshot_topic_day_blocks(KeywordSearchRequest(
            "character_01", version, literal_terms=("调参", "自我介绍"), limit=1,
            cursor=day_hits.next_cursor,
        ))
        assert [m.day_block.acquire_date for m in day_hits_2.items] == [date(2026, 3, 10)]
        assert day_hits_2.next_cursor is None

        secret_topic_hits = await service.search_snapshot_topic_day_blocks(KeywordSearchRequest(
            "character_01", version, literal_terms=("隐藏暗号原话",),
        ))
        assert secret_topic_hits.items == ()
