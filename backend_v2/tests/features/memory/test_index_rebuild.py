"""验证基于 SQLite 真源的全量与单角色向量索引重建能力。"""

from datetime import date, datetime, timezone

import pytest
from qdrant_client import models
from sqlalchemy import update

from contracts.memory import IndexRebuildResult
from features.memory import MemoryIndexRebuildService, migrate
from features.memory.domain.event.card import CardActor, CardEvent, CardState, EventCard
from features.memory.domain.index_representation import version_key
from features.memory.domain.topic.document import (
    TopicCurrentState, TopicDocument, TopicEntry, TopicEntryKind,
    TopicIdentity, TopicSegment,
)
from features.memory.domain.event.retrieval import EventRecallConfig
from features.memory.domain.topic.retrieval import TopicRecallConfig
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.vector.qdrant_index_store import EVENT_COLLECTION, TOPIC_COLLECTION, QdrantMemoryIndexStore
from features.memory.store.orm_models import (
    MemoryDocumentVersionRow, MemoryEventCardRow, MemoryTopicRow,
)
from infrastructure.qdrant import open_qdrant
from infrastructure.sqlite import open_sqlite
from shared.errors import StoredPayloadError

from .test_event_indexing import StubDenseEncoder


DAY = date(2026, 8, 12)
TS = datetime(2026, 8, 12, 12, 0, tzinfo=timezone.utc)


async def _seed_event_card(
    db, *, card_id: str, char_id: str, name: str, statement: str,
    rev: int = 1, state: CardState = CardState.STAGED,
) -> EventCard:
    card = EventCard(
        card_id=card_id,
        character_id=char_id,
        name=name,
        events=(CardEvent(
            entry_id=f"{card_id}-e1",
            actor=CardActor.USER,
            statement=statement,
            acquire_time=DAY,
            source_turn_ids=("t1",),
            evidence_quotes=(statement,),
        ),),
    )
    digest = card.content_hash()
    async with db.transaction() as session:
        session.add(MemoryEventCardRow(
            card_id=card_id,
            character_id=char_id,
            acquire_date=DAY,
            name=name,
            state=state.value,
            linked_topic_id=None,
            forgetfulness=card.forgetfulness,
            current_revision=rev,
            content_hash=digest,
            pool="hot",
            created_at=TS,
            updated_at=TS,
        ))
        session.add(MemoryDocumentVersionRow(
            document_id=card_id,
            revision=rev,
            kind="event",
            parent_revision=None,
            content_hash=digest,
            document_json=card.to_json(),
            format_version=card.format_version,
            created_at=TS,
        ))
    return card


async def _seed_topic(db, *, topic_id: str, char_id: str, name: str, rev: int = 1) -> TopicDocument:
    entry = TopicEntry(
        entry_id=f"{topic_id}-e1",
        kind=TopicEntryKind.EVENT,
        actor=CardActor.USER,
        statement=f"推进 {name} 的核心实现",
        acquire_time=DAY,
        source_turn_ids=("t1",),
        evidence_quotes=(name,),
    )
    doc = TopicDocument(
        topic_id=topic_id,
        character_id=char_id,
        name=name,
        identity=TopicIdentity(f"{name} 长期项目", ("t1",), (name,)),
        current_state=TopicCurrentState(f"{name} 正在推进。", (entry.entry_id,)),
        entries=(entry,),
        segments=(TopicSegment(
            cut_end_date=None,
            segment_title="当前阶段",
            topic_identity=f"{name} 当前开发阶段",
            current_state=None,
        ),),
    )
    digest = doc.content_hash()
    async with db.transaction() as session:
        session.add(MemoryTopicRow(
            topic_id=topic_id,
            character_id=char_id,
            name=name,
            current_revision=rev,
            content_hash=digest,
            pool="hot",
            published_at=TS,
            created_at=TS,
            updated_at=TS,
        ))
        session.add(MemoryDocumentVersionRow(
            document_id=topic_id,
            revision=rev,
            kind="topic",
            parent_revision=None,
            content_hash=digest,
            document_json=doc.to_json(),
            format_version=doc.format_version,
            created_at=TS,
        ))
    return doc


async def test_full_rebuild_recovers_after_dimension_change_and_skips_discarded(tmp_path):
    async with open_sqlite(tmp_path / "rebuild.db") as db, open_qdrant(tmp_path / "qdrant") as qdrant:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        c1_card = await _seed_event_card(
            db, card_id="card-1", char_id="c1", name="桌宠记忆重构", statement="完成向量重建接口", rev=2,
        )
        await _seed_event_card(
            db, card_id="card-discarded", char_id="c1", name="已废弃卡片", statement="不应进入索引",
            rev=1, state=CardState.DISCARDED,
        )
        await _seed_event_card(
            db, card_id="card-2", char_id="c2", name="毕业论文实验", statement="跑完对比实验", rev=1,
        )
        await _seed_topic(db, topic_id="topic-1", char_id="c1", name="桌宠项目", rev=3)

        # 先用 8 维建一次旧集合，模拟模型或维度升级前的历史索引。
        old_index = QdrantMemoryIndexStore(qdrant, StubDenseEncoder(dimension=8, model="old-embed"))
        await MemoryIndexRebuildService(store, old_index).rebuild()

        # 切换到 16 维新编码器，按小批量触发全量重建。
        new_index = QdrantMemoryIndexStore(qdrant, StubDenseEncoder(dimension=16, model="new-embed"))
        result = await MemoryIndexRebuildService(store, new_index, batch_size=1).rebuild()

        assert result == IndexRebuildResult(
            event_cards=2,
            topics=1,
            event_points=4,   # 每张卡：card_name + 1 个日块
            topic_points=5,   # topic_name + topic_identity + topic_state + segment_identity + 1 个日块
            character_id=None,
        )

        # 验证集合维度已切换为 16 且可正常检索事件卡与主题。
        query_card = EventCard(
            card_id="query-1",
            character_id="c1",
            name="桌宠记忆重构",
            events=(CardEvent(
                entry_id="qe1", actor=CardActor.USER, statement="测试桌宠项目检索",
                acquire_time=DAY, source_turn_ids=("tq",), evidence_quotes=("桌宠",),
            ),),
        )
        event_groups = await new_index.search_event_cards(
            (query_card,),
            versions=(version_key(c1_card.card_id, 2), version_key("card-discarded", 1)),
            config=EventRecallConfig(),
        )
        assert [hit.card_id for hit in event_groups[0].hits] == ["card-1"]

        topic_groups = await new_index.search_topics(
            (query_card,),
            versions=(version_key("topic-1", 3),),
            config=TopicRecallConfig(),
        )
        assert [hit.topic_id for hit in topic_groups[0].hits] == ["topic-1"]


async def test_single_character_rebuild_cleans_stale_points_without_touching_others(tmp_path):
    async with open_sqlite(tmp_path / "char_rebuild.db") as db, open_qdrant(tmp_path / "qdrant") as qdrant:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        await _seed_event_card(db, card_id="card-c1", char_id="c1", name="角色一事件", statement="记录一")
        await _seed_event_card(db, card_id="card-c2", char_id="c2", name="角色二事件", statement="记录二")
        await _seed_topic(db, topic_id="topic-c1", char_id="c1", name="角色一主题")
        await _seed_topic(db, topic_id="topic-c2", char_id="c2", name="角色二主题")

        encoder = StubDenseEncoder(dimension=8)
        index_store = QdrantMemoryIndexStore(qdrant, encoder)
        service = MemoryIndexRebuildService(store, index_store)
        await service.rebuild()

        # 人为向 c1 写入一条残留孤立点，验证单角色重建会清理它且不影响 c2。
        await qdrant.upsert(
            EVENT_COLLECTION,
            points=[models.PointStruct(
                id="00000000-0000-0000-0000-000000000001",
                payload={"character_id": "c1", "card_id": "stale-card", "revision": 1},
                vector={"dense": [0.1] * 8},
            )],
            wait=True,
        )

        result = await service.rebuild(character_id="c1")
        assert result.character_id == "c1"
        assert result.event_cards == 1
        assert result.topics == 1

        c1_events = await qdrant.count(
            EVENT_COLLECTION,
            count_filter=models.Filter(must=[
                models.FieldCondition(key="character_id", match=models.MatchValue(value="c1")),
            ]),
            exact=True,
        )
        c2_events = await qdrant.count(
            EVENT_COLLECTION,
            count_filter=models.Filter(must=[
                models.FieldCondition(key="character_id", match=models.MatchValue(value="c2")),
            ]),
            exact=True,
        )
        c2_topics = await qdrant.count(
            TOPIC_COLLECTION,
            count_filter=models.Filter(must=[
                models.FieldCondition(key="character_id", match=models.MatchValue(value="c2")),
            ]),
            exact=True,
        )
        assert c1_events.count == 2  # 残留点已清理，仅剩 card-c1 的 2 个分区
        assert c2_events.count == 2
        assert c2_topics.count == 5


async def test_rebuild_on_empty_database_and_aborts_before_wipe_on_corrupted_hash(tmp_path):
    async with open_sqlite(tmp_path / "empty.db") as db, open_qdrant(tmp_path / "qdrant") as qdrant:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        index_store = QdrantMemoryIndexStore(qdrant, StubDenseEncoder(dimension=8))
        service = MemoryIndexRebuildService(store, index_store)

        empty_result = await service.rebuild()
        assert empty_result == IndexRebuildResult(
            event_cards=0, topics=0, event_points=0, topic_points=0, character_id=None,
        )

        # 写入一张有效卡并建好索引后，故意篡改 SQLite 指纹，重建必须先报错且不清空旧向量。
        await _seed_event_card(db, card_id="card-ok", char_id="c1", name="有效事件", statement="内容正常")
        await service.rebuild()
        before = await qdrant.count(EVENT_COLLECTION, exact=True)
        assert before.count == 2

        async with db.transaction() as session:
            await session.execute(
                update(MemoryEventCardRow)
                .where(MemoryEventCardRow.card_id == "card-ok")
                .values(content_hash="tampered-hash")
            )

        with pytest.raises(StoredPayloadError):
            await service.rebuild()

        after = await qdrant.count(EVENT_COLLECTION, exact=True)
        assert after.count == 2
