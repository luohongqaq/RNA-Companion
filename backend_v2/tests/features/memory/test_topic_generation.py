"""验证 Topic 正文模型、输入组装、四类去向校验、3 日建档门槛与三次纠错。"""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from contracts.character import CharacterProfile
from features.memory import migrate
from features.memory.domain.event.card import CardActor, CardEvent, CardState, EventCard
from features.memory.domain.event.delta import EventDeltaKind, EventSettlementState
from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.job import ClaimedMemoryJob, LLM_OUTPUT_ATTEMPTS_EXHAUSTED, MemoryTaskKind
from features.memory.domain.topic.document import (
    TopicCurrentState, TopicDocument, TopicEntry, TopicEntryKind,
    TopicIdentity, TopicPlanResolution,
)
from features.memory.domain.topic.generation import (
    PublishedTopic, TopicAction, TopicInput, TopicOperationKind, TopicOutputError, TopicReviewSource,
)
from features.memory.domain.topic.progress import TopicJobProgress
from features.memory.domain.topic.retrieval import LinkedTopicNavigation, TopicRecallConfig, TopicVectorGroup, TopicVectorHit
from features.memory.retrieval.related_retrieval import RelatedMemoryRetrieval
from features.memory.vector.qdrant_index_store import QdrantMemoryIndexStore
from features.memory.domain.event.retrieval import RelatedEventCard, RelatedEventRecall, StoredEventCardRecord
from features.memory.production.topic.generator import TopicGenerator
from features.memory.production.topic.input_processor import TopicInputProcessor
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.production.topic.output_parser import TopicOutputParser
from features.memory.store.orm_models import (
    MemoryDocumentVersionRow, MemoryEventCardRow, MemoryEventDeltaRow, MemoryTopicRow,
)
from infrastructure.sqlite import open_sqlite
from shared.llm import LlmResponse, LlmUsage
from .test_event_input import _insert_card


D1 = date(2026, 3, 5)
D2 = date(2026, 3, 12)
D3 = date(2026, 3, 20)
D4 = date(2026, 3, 21)


def _card(cid: str, name: str, statement: str, day: date, turn_id: str, quote: str) -> EventCard:
    return EventCard(
        card_id=cid, character_id="c1", name=name,
        events=(CardEvent(
            entry_id=f"{cid}-e1", actor=CardActor.USER, statement=statement,
            acquire_time=day, source_turn_ids=(turn_id,), evidence_quotes=(quote,),
        ),),
    )


async def test_direct_recall_merges_names_entries_and_segments_per_card_and_topic_version():
    cards = tuple(_card(cid, cid, "尝试陶艺", D1, "t", "陶艺") for cid in ("a", "b"))
    client, encoder = AsyncMock(), AsyncMock()
    client.collection_exists.return_value = True
    encoder.model_version = "v"
    vectors = [[1.0, 0.0], [0.0, 1.0], [-1.0, 0.0], [0.0, -1.0]]
    encoder.encode_queries.return_value = vectors

    def grouped_result(*hits):
        return SimpleNamespace(groups=[
            SimpleNamespace(hits=[
                SimpleNamespace(payload={"topic_id": tid, "revision": 1, "section_key": key,
                                         "version_key": f"{tid}:1", "fingerprint": tid}, score=score)
            ])
            for tid, key, score in hits
        ])

    client.query_points_groups.side_effect = [
        grouped_result(), grouped_result(("x", "topic_identity", .7)), grouped_result(("x", "topic_state", .6)),
        grouped_result(("y", "segment_identity:1", .9)), grouped_result(("x", "segment_state:1", .5)),
        grouped_result(("x", "entry:event:e1", .95)),
        grouped_result(("y", "topic_name", .8)), grouped_result(), grouped_result(),
        grouped_result(), grouped_result(),
        grouped_result(("z", "entry:plan:p2", .6)),
    ]
    versions = tuple(f"{tid}:1" for tid in ("x", "y", "z"))
    groups = await QdrantMemoryIndexStore(client, encoder).search_topics(
        cards, versions=versions, config=TopicRecallConfig(),
    )
    encoder.encode_queries.assert_awaited_once_with(["a", "a\n尝试陶艺", "b", "b\n尝试陶艺"])
    calls = client.query_points_groups.await_args_list
    assert len(calls) == 12
    assert all(call.kwargs["group_by"] == "topic_id" and call.kwargs["group_size"] == 1 for call in calls)
    assert all(call.kwargs["query_filter"].must[-1].match.any == list(versions) for call in calls)
    assert [call.kwargs["query_filter"].must[-2].match.value for call in calls] == [
        "topic_name", "topic_identity", "topic_state", "segment_identity", "segment_state", "topic_entry",
    ] * 2
    assert [call.kwargs["query"] for call in calls] == [vectors[0]] + [vectors[1]] * 5 + [vectors[2]] + [vectors[3]] * 5
    assert groups[0].hits[0].paths == ("entry:event:e1",)
    assert [(hit.topic_id, hit.score) for hit in groups[0].hits] == [("x", .95), ("y", .9)]
    assert [hit.topic_id for hit in groups[1].hits] == ["y", "z"]


async def test_related_topics_merge_per_card_after_version_and_pool_checks():
    cards = tuple(_card(cid, cid, "尝试陶艺", D1, "t", "陶艺") for cid in ("a", "b"))
    store, index = AsyncMock(), AsyncMock()
    index.search_topics.return_value = (
        TopicVectorGroup("a", (
            TopicVectorHit("a", "x", 1, .5), TopicVectorHit("a", "y", 1, .8),
            TopicVectorHit("a", "old", 1, .99),
        )),
        TopicVectorGroup("b", ()),
    )
    store.read_topics_by_ids.return_value = {
        tid: SimpleNamespace(
            revision=2 if tid == "old" else 1,
            pool="cold" if tid == "cold" else "hot",
            document=SimpleNamespace(
                name=f"主题-{tid}",
                identity=SimpleNamespace(description=f"边界-{tid}"),
                current_state=SimpleNamespace(text=f"现状-{tid}"),
            ),
        )
        for tid in ("x", "y", "old", "cold")
    }
    retrieval = RelatedMemoryRetrieval(store, index)
    retrieval.recall_linked_topics = AsyncMock(return_value=(
        LinkedTopicNavigation("b", (("cold", .99), ("y", .7))),
        LinkedTopicNavigation("a", (("x", .9),)),
    ))
    ids, topics = await retrieval.recall_related_topics(cards)
    assert ids == {"a": ("x", "y"), "b": ("y",)}
    assert set(topics) == {"x", "y"}
    store.read_topics_by_ids.assert_awaited_once()


async def _insert_topic(db, document: TopicDocument, *, revision: int = 1) -> PublishedTopic:
    now = datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc)
    filled = document.fill_entry_ids()
    digest = filled.content_hash()
    async with db.transaction() as session:
        session.add(MemoryTopicRow(
            topic_id=filled.topic_id, character_id=filled.character_id, name=filled.name,
            current_revision=revision, content_hash=digest, pool="hot",
            published_at=now, created_at=now, updated_at=now,
        ))
        session.add(MemoryDocumentVersionRow(
            document_id=filled.topic_id, revision=revision, kind="topic", parent_revision=None,
            content_hash=digest, document_json=filled.to_json(), format_version=filled.format_version,
            created_at=now,
        ))
    return PublishedTopic(filled.topic_id, revision, digest, filled)


async def _insert_delta(
    db, *, delta_id: str, card_id: str, day: date, source_job_id: str,
    prev_rev: int | None, next_rev: int, kind: EventDeltaKind, created_at: datetime,
) -> None:
    async with db.transaction() as session:
        session.add(MemoryEventDeltaRow(
            delta_id=delta_id, character_id="c1", card_id=card_id, acquire_date=day,
            source_window_id="w1", source_job_id=source_job_id,
            prev_revision=prev_rev, next_revision=next_rev, delta_kind=kind.value,
            changes_json={"changed_entry_ids": [f"{card_id}-e1"]},
            settlement_state=EventSettlementState.PENDING.value, created_at=created_at,
        ))


def test_topic_document_roundtrip_visibility_and_evidence_hash_stability():
    e1 = TopicEntry(
        entry_id="te-1", kind=TopicEntryKind.EVENT, actor=CardActor.USER,
        statement="备份有 120 张照片", acquire_time=D3,
        source_turn_ids=("t1",), evidence_quotes=("120张",),
    )
    e2 = TopicEntry(
        entry_id="te-2", kind=TopicEntryKind.EVENT, actor=CardActor.USER,
        statement="实际备份有 102 张照片", acquire_time=D3,
        source_turn_ids=("t2",), evidence_quotes=("实际102张",), corrects_entry_id="te-1",
    )
    p1 = TopicEntry(
        entry_id="tp-1", kind=TopicEntryKind.PLAN, actor=CardActor.USER,
        statement="打算补完人物标签", acquire_time=D3, target_time=date(2026, 4, 30),
        resolution=TopicPlanResolution.OPEN, source_turn_ids=("t2",), evidence_quotes=("补标签",),
    )
    doc = TopicDocument(
        topic_id="topic-1", character_id="c1", name="相册整理",
        identity=TopicIdentity("整理个人照片相册", ("t1",), ("整理相册",)),
        current_state=TopicCurrentState("已确认备份 102 张，计划补人物标签。", ("te-2", "tp-1")),
        entries=(e1, e2, p1),
    )
    restored = TopicDocument.from_stored(doc.to_json())
    assert restored == doc
    assert [entry.entry_id for entry in doc.collect_visible_entries()] == ["te-2", "tp-1"]

    # 仅补充来源和原话不改变 content_hash。
    more_evidence = replace(
        doc,
        entries=(e1, replace(e2, source_turn_ids=("t2", "t3"), evidence_quotes=("实际102张", "确实102张")), p1),
    )
    assert more_evidence.content_hash() == doc.content_hash()


async def test_topic_create_update_evidence_only_and_pending_end_to_end(tmp_path):
    t0 = datetime(2026, 3, 21, 10, 0, tzinfo=timezone.utc)
    # 已有主题：相册整理
    existing_topic = TopicDocument(
        topic_id="topic-album", character_id="c1", name="相册整理",
        identity=TopicIdentity("哥哥整理相册的长期项目", ("old-t1",), ("整理相册",)),
        current_state=TopicCurrentState("已完成分类和备份。", ("te-1", "te-2")),
        entries=(
            TopicEntry(
                entry_id="te-1", kind=TopicEntryKind.EVENT, actor=CardActor.USER,
                statement="已完成相册分类", acquire_time=D3,
                source_turn_ids=("old-t1",), evidence_quotes=("分类完了",),
            ),
            TopicEntry(
                entry_id="te-2", kind=TopicEntryKind.EVENT, actor=CardActor.USER,
                statement="该次备份有 120 张照片", acquire_time=D3,
                source_turn_ids=("old-t2",), evidence_quotes=("120张",),
            ),
        ),
    )

    # 本批 3 张卡：card-linked（已绑定相册整理，含两条增量）、card-book（未绑定，凑齐3天建档）、card-pottery（暂存）
    card_linked = _card("card-linked", "相册整理", "实际备份是 102 张，且再次确认分类完成", D4, "t-link", "实际102张")
    card_book_3 = _card("card-book-3", "社区读书会", "完成首次共读", D4, "t-b3", "今天第一次共读")
    card_pottery = _card("card-pottery", "陶艺体验课", "刚报名等确认", D4, "t-pot", "报了陶艺课")
    # 历史 STAGED 召回卡（分别在 D1、D2，帮 card-book-3 凑够 3 个不同获知日）
    hist_book_1 = _card("hist-b1", "社区读书会", "选好了共读书目", D1, "t-b1", "选好书了")
    hist_book_2 = _card("hist-b2", "社区读书会", "邀请成员参加共读", D2, "t-b2", "邀请了大家")

    async with open_sqlite(tmp_path / "topic_gen.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        published_topic = await _insert_topic(db, existing_topic)
        await _insert_card(db, card_linked, D4, state="linked")
        await _insert_card(db, card_book_3, D4, state="staged")
        await _insert_card(db, card_pottery, D4, state="staged")
        async with db.transaction() as session:
            row = await session.get(MemoryEventCardRow, "card-linked")
            row.linked_topic_id = published_topic.topic_id

        await _insert_delta(db, delta_id="d1", card_id="card-linked", day=D4, source_job_id="ej1",
                            prev_rev=1, next_rev=2, kind=EventDeltaKind.UPDATE, created_at=t0)
        await _insert_delta(db, delta_id="d2", card_id="card-linked", day=D4, source_job_id="ej2",
                            prev_rev=2, next_rev=2, kind=EventDeltaKind.EVIDENCE_ONLY, created_at=t0 + timedelta(seconds=1))
        await _insert_delta(db, delta_id="d3", card_id="card-book-3", day=D4, source_job_id="ej3",
                            prev_rev=None, next_rev=1, kind=EventDeltaKind.CREATE, created_at=t0 + timedelta(seconds=2))
        await _insert_delta(db, delta_id="d4", card_id="card-pottery", day=D4, source_job_id="ej4",
                            prev_rev=None, next_rev=1, kind=EventDeltaKind.CREATE, created_at=t0 + timedelta(seconds=3))

        retrieval = AsyncMock()
        retrieval.recall_staged_events.return_value = (
            RelatedEventRecall(
                "card-book-3",
                (
                    RelatedEventCard(StoredEventCardRecord("hist-b1", "c1", 1, hist_book_1.content_hash(), CardState.STAGED, None, D1, hist_book_1), 0.9, 0.95),
                    RelatedEventCard(StoredEventCardRecord("hist-b2", "c1", 1, hist_book_2.content_hash(), CardState.STAGED, None, D2, hist_book_2), 0.85, 0.91),
                ),
            ),
            RelatedEventRecall("card-pottery", ()),
        )
        retrieval.recall_related_topics.return_value = ({"card-book-3": (), "card-pottery": ()}, {})

        processor = TopicInputProcessor(
            store, AsyncMock(return_value=CharacterProfile("绊", "哥哥", "角色卡", "系统")), retrieval=retrieval,
        )
        job = ClaimedMemoryJob(
            "tj-1", MemoryTaskKind.CONSOLIDATE_TOPIC, "c1", "w1", "generate", 1,
            TopicJobProgress(delta_ids=("d1", "d2", "d3", "d4"), card_ids=("card-linked", "card-book-3", "card-pottery")),
        )
        topic_input = await processor.prepare_topic(job)
        request = processor.build_topic_request(topic_input)

        # 验证同卡多条增量合并展示在 pending_deltas，本批卡与公共候选池分离，且审核快照不含 system_prompt。
        batch_cards = request.payload["BATCH_CARDS"]
        hist_cards = request.payload["CANDIDATE_HISTORICAL_CARDS"]
        topics = request.payload["CANDIDATE_TOPICS"]
        assert [c["event_card_id"] for c in batch_cards] == [1, 2, 3]
        assert [c["event_card_id"] for c in hist_cards] == [4, 5]
        assert len(batch_cards[0]["pending_deltas"]) == 2
        assert batch_cards[0]["linked_topic_id"] == 1
        assert "linked_topic_id" not in batch_cards[1]
        assert [t["topic_id"] for t in topics] == [1]
        assert request.payload["MIN_DISTINCT_DAYS"] == 3
        assert "DISCUSSION_DAYS" not in request.payload and "GROUPS" not in request.payload
        assert "system_prompt" not in request.review_source().to_json()
        assert TopicReviewSource.from_json(request.review_source().to_json()).user_appellation == "哥哥"

        n = request.references.numbering
        model_json = json.dumps({
            "applications": [
                {
                    "action": "update",
                    "target_topic_id": n.topic_number("topic-album"),
                    "operations": [
                        {
                            "kind": "merge_evidence",
                            "event_card_ids": [n.card_number("card-linked")],
                            "source_refs": [n.turn_number("t-link")],
                            "target_entry_id": n.entry_number("te-1"),
                            "entry": None,
                        },
                        {
                            "kind": "update",
                            "event_card_ids": [n.card_number("card-linked")],
                            "source_refs": [n.turn_number("t-link")],
                            "target_entry_id": n.entry_number("te-2"),
                            "entry": {"statement": "该次备份实际有 102 张照片。"},
                        },
                    ],
                    "discussion_source_refs": [],
                    "reason": "更新已绑定相册整理主题并更正备份照片数。",
                    "topic": "相册整理",
                    "topic_identity": None,
                    "current_state": {
                        "text": "已完成分类，确认实际备份 102 张照片。",
                        "source_entries": [{"entry_id": n.entry_number("te-1")}, {"operation_id": 2}],
                    },
                },
                {
                    "action": "create",
                    "target_topic_id": None,
                    "operations": [
                        {
                            "kind": "add", "event_card_ids": [n.card_number(card)],
                            "source_refs": [n.turn_number(turn)], "target_entry_id": None,
                            "entry": {"statement": statement, "kind": "event", "actor": "user"},
                        }
                        for card, turn, statement in (
                            ("card-book-3", "t-b3", "完成第一次共读。"),
                            ("hist-b1", "t-b1", "选好共读书目。"),
                            ("hist-b2", "t-b2", "邀请成员参加共读。"),
                        )
                    ],
                    "discussion_source_refs": [n.turn_number("t-b1"), n.turn_number("t-b2"), n.turn_number("t-b3")],
                    "reason": "三天实质讨论围绕同一个社区读书会，满足建档门槛。",
                    "topic": "社区读书会",
                    "topic_identity": {
                        "description": "哥哥参与组织的社区读书会。",
                        "source_refs": [n.turn_number("t-b1"), n.turn_number("t-b3")],
                    },
                    "current_state": {
                        "text": "已完成第一次共读。",
                        "source_entries": [{"operation_id": 1}],
                    },
                },
            ],
            "pending_event_card_ids": [n.card_number("card-pottery")],
        }, ensure_ascii=False)

        result = TopicOutputParser.parse_topic_output(model_json, request)
        # 15 个不连续的获知日。边界日的事件和计划共用一个名额，旧记录只在正式正文中保留。
        history = tuple(
            replace(existing_topic.entries[0], entry_id=f"day-{i}", acquire_time=D3 - timedelta(days=2 * i),
                    source_turn_ids=(f"source-{i}",))
            for i in range(14, 0, -1)
        )
        plan = replace(history[1], entry_id="plan", kind=TopicEntryKind.PLAN,
                       resolution=TopicPlanResolution.OPEN, target_time=D4)
        long_doc = replace(existing_topic, entries=(*history, plan, *existing_topic.entries))
        long_topic = replace(published_topic, document=long_doc, content_hash=long_doc.content_hash())
        linked_input = replace(topic_input, related_topics={long_doc.topic_id: long_topic})
        assert linked_input.select_topic_entries(long_topic) == existing_topic.entries
        # 绑定卡的旧变更日即使在近期之外也要展示，不能丢失现状依据。
        older_deltas = tuple(replace(d, acquire_date=history[0].acquire_time) for d in topic_input.deltas)
        older_input = replace(linked_input, deltas=older_deltas)
        assert older_input.select_topic_entries(long_topic) == (history[0], *existing_topic.entries)
        # 跨日更正只带回能够唯一定位的旧条目。相同来源命中两条时不能替模型猜测。
        record = linked_input.batch_event_cards[0]
        correction = replace(record.card.events[0], corrects_entry_id="original")
        original = replace(record.card.events[0], entry_id="original", acquire_time=history[0].acquire_time,
                           source_turn_ids=history[0].source_turn_ids)
        corrected_card = replace(record.card, events=(original, correction))
        correction_input = replace(linked_input, batch_event_cards=(replace(record, card=corrected_card),),
                                   related_topic_ids_by_card={record.card_id: (long_doc.topic_id,)})
        assert correction_input.select_topic_entries(long_topic) == (history[0], *existing_topic.entries)
        ambiguous = replace(long_doc, entries=(*long_doc.entries, replace(history[0], entry_id="duplicate")))
        assert correction_input.select_topic_entries(replace(long_topic, document=ambiguous)) == existing_topic.entries
        # 同一主题被另一张未绑定卡召回时，合入普通召回的最近 7 个获知日。
        mixed = replace(linked_input, related_topic_ids_by_card={
            **linked_input.related_topic_ids_by_card, "card-book-3": (long_doc.topic_id,),
        })
        long_request = processor.build_topic_request(mixed)
        visible = long_request.references.numbering.entry_ids
        assert "day-14" not in visible and "source-14" not in long_request.references.numbering.turn_ids
        # 历史卡 3 月 5 日落在 4 日与 6 日间，额外展示这两日。
        assert "day-6" in visible and "day-7" in visible and "day-8" in visible
        assert "day-9" not in visible and "plan" not in visible
        assert len(long_request.payload["CANDIDATE_TOPICS"][0]["entries"]) == len(visible)
        assert long_request.review_source().base_topics[0].document == long_doc
        # 原有条目的临时编号随材料变化，按新编号表重建模型引用。
        long_output = json.loads(model_json)
        state = long_output["applications"][0]["current_state"]
        state["source_entries"][0]["entry_id"] = long_request.references.numbering.entry_number("te-1")
        for operation in long_output["applications"][0]["operations"]:
            old_number = operation["target_entry_id"]
            if old_number is not None:
                operation["target_entry_id"] = long_request.references.numbering.entry_number(n.entry_id(old_number))
        updated = TopicOutputParser.parse_topic_output(json.dumps(long_output), long_request)
        assert updated.applications[0].document.entries[0] == history[0]
        assert updated.applications[0].document.current_state.source_entry_ids[0] == "te-1"
        assert len(result.applications) == 2
        assert result.pending_card_ids == ("card-pottery",)
        assert result.assessed_delta_ids == ("d4",)

        # 同日两条独立记录，补证只改第一条的来源，更正只替换第二条的内容。
        update_app = result.applications[0]
        assert update_app.action is TopicAction.UPDATE and not update_app.is_evidence_only
        assert update_app.document.entries[0].source_turn_ids == ("old-t1", "t-link")
        assert [e.entry_id for e in update_app.document.entries] == ["te-1", "te-2"]
        corrected = update_app.document.entries[1]
        assert corrected.acquire_time == D3 and corrected.source_turn_ids == ("t-link",)
        assert corrected.statement == "该次备份实际有 102 张照片。"
        assert update_app.document.current_state.source_entry_ids == ("te-1", "te-2")

        # 检查新建申请：3 条目齐全且自动回填了原话。
        create_app = result.applications[1]
        assert create_app.action is TopicAction.CREATE
        assert len(create_app.document.entries) == 3
        assert [e.acquire_time for e in create_app.document.entries] == [D1, D2, D4]
        assert create_app.document.current_state.source_entry_ids == (create_app.document.entries[2].entry_id,)
        assert create_app.document.entries[2].evidence_quotes == ("今天第一次共读",)

        # 校验硬规则拦截：新建只有 2 天讨论日时拒绝。
        bad_days = json.loads(model_json)
        bad_days["applications"][1]["discussion_source_refs"] = [n.turn_number("t-b1"), n.turn_number("t-b2")]
        with pytest.raises(TopicOutputError, match="至少需要 3 个不同获知日"):
            TopicOutputParser.parse_topic_output(json.dumps(bad_days, ensure_ascii=False), request)

        # 已绑定卡必须更新原主题。
        bad_linked = {"applications": [], "pending_event_card_ids": [
            n.card_number("card-linked"), n.card_number("card-book-3"), n.card_number("card-pottery"),
        ]}
        with pytest.raises(TopicOutputError, match="已绑定主题的事件卡不能暂存"):
            TopicOutputParser.parse_topic_output(json.dumps(bad_linked, ensure_ascii=False), request)

        # 校验 TopicGenerator 3 次纠错（1 次失败后第 2 次修正成功，以及 3 次耗尽）。
        writer = AsyncMock()
        writer.write.side_effect = [
            LlmResponse("m", "not-json", usage=LlmUsage(10, 5)),
            LlmResponse("m", model_json, usage=LlmUsage(20, 10)),
        ]
        generator = TopicGenerator(
            processor, TopicOutputParser(), AsyncMock(),
            writer=writer, review_writer=AsyncMock(), append_usage=AsyncMock(return_value=True),
        )
        progress = await generator.generate(MemoryJobExecutionContext(job))
        assert len(progress.applications) == 2 and progress.review_source is not None
        assert writer.write.await_count == 2
        second_messages = writer.write.await_args_list[1].args[0]
        assert any("JSON" in str(msg.content) for msg in second_messages)

        # 进度可干净序列化往返。
        roundtrip = TopicJobProgress.from_json(progress.to_json())
        assert roundtrip == progress
        generator.review_writer.write.return_value = LlmResponse(
            "m", '{"decision":"pass","reason":"逐项核实","changes":[]}',
        )
        reviewed = await generator.review(MemoryJobExecutionContext(replace(job, stage="review", progress=roundtrip)))
        assert reviewed.applications == progress.applications
        assert reviewed.assessed_delta_ids == ("d4",)
        assert TopicJobProgress.from_json(reviewed.to_json()) == reviewed
        assert roundtrip.pending_card_ids == ("card-pottery",)
        assert "pending" not in progress.to_json()
        legacy = progress.to_json()
        legacy.pop("pending_card_ids")
        legacy["pending"] = [n.card_number("card-pottery")]
        assert TopicJobProgress.from_json(legacy) == progress

        writer.write.reset_mock()
        writer.write.side_effect = [LlmResponse("m", "bad")] * 3
        with pytest.raises(TopicOutputError) as exc:
            await generator.generate(MemoryJobExecutionContext(job))
        assert exc.value.error_type == LLM_OUTPUT_ATTEMPTS_EXHAUSTED
        assert writer.write.await_count == 3


def _timeline_request(*days, with_plan=False):
    records = []
    for number, day in enumerate(days, 1):
        card = _card(f"card-{number}", "读书会", "准备共读", day, f"turn-{number}", f"原话{number}")
        records.append(StoredEventCardRecord(
            card.card_id, "c1", 1, card.content_hash(), CardState.STAGED, None, day, card,
        ))
    first = TopicEntry(
        entry_id="first", kind=TopicEntryKind.EVENT, actor=CardActor.USER, statement="确定书目",
        acquire_time=D2, occurrence_time=D1, source_turn_ids=("old",), evidence_quotes=("定了",),
    )
    last = replace(first, entry_id="last", acquire_time=D4, statement="开始共读")
    if with_plan:
        last = replace(
            last, kind=TopicEntryKind.PLAN, statement="计划共读", occurrence_time=None, target_time=D4 + timedelta(days=7),
            resolution=TopicPlanResolution.OPEN, actor=CardActor.OTHER,
        )
    doc = TopicDocument(
        topic_id="book", character_id="c1", name="读书会", entries=(first, last),
        identity=TopicIdentity("共读活动", ("old",), ("定了",)),
        current_state=TopicCurrentState("已开始", ("last",)),
    )
    return TopicInputProcessor.build_topic_request(TopicInput(
        character_id="c1", user_appellation="哥哥", deltas=(), batch_event_cards=tuple(records),
        recalled_event_groups=(), related_topic_ids_by_card={r.card_id: ("book",) for r in records},
        related_topics={"book": PublishedTopic("book", 1, doc.content_hash(), doc)},
    ))


def _add_entry(numbers, statement):
    return {
        "kind": "add", "event_card_ids": numbers, "source_refs": numbers, "target_entry_id": None,
        "entry": {"kind": "event", "actor": "user", "statement": statement},
    }


def _apply_operations(request, operations, state=None):
    output = {
        "applications": [{
            "action": "update", "target_topic_id": 1, "topic": "读书会", "reason": "补全共读记录",
            "topic_identity": None, "current_state": state, "discussion_source_refs": [],
            "operations": operations,
        }],
        "pending_event_card_ids": [],
    }
    return TopicOutputParser.parse_topic_output(json.dumps(output), request).applications[0]


@pytest.mark.parametrize("dates,expected", [
    ({}, D1), ({"occurrence_time": None}, None), ({"occurrence_time": D2.isoformat()}, D2),
])
def test_topic_update_occurrence_time(dates, expected):
    request = _timeline_request(D4)
    operation = {
        "kind": "update", "event_card_ids": [1], "source_refs": [1], "target_entry_id": 1,
        "entry": {"statement": "确定共读书目", **dates},
    }
    updated = _apply_operations(request, [operation]).document.entries[0]
    assert updated.occurrence_time == expected
    assert updated.acquire_time == D2


def test_topic_update_inherits_omitted_fields_and_clears_explicit_null_date():
    request = _timeline_request(D4 + timedelta(days=1), with_plan=True)
    original = request.related_topics["book"].document.entries[1]
    operation = {
        "kind": "update", "event_card_ids": [1], "source_refs": [1], "target_entry_id": 2,
        "entry": {"statement": "计划每周共读"},
    }
    result = _apply_operations(request, [operation])
    updated = result.document.entries[1]
    assert updated == replace(
        original, statement="计划每周共读", source_turn_ids=("turn-1",), evidence_quotes=("原话1",),
    )
    assert result.operations[0].entry == updated
    assert original.statement == "计划共读"

    operation["entry"].update(target_time=None, resolution="done", statement="共读已完成")
    finished = _apply_operations(request, [operation]).document.entries[1]
    assert finished == replace(updated, target_time=None, resolution=TopicPlanResolution.DONE, statement="共读已完成")
    operation["entry"]["kind"] = "event"
    with pytest.raises(TopicOutputError, match="不能改变原条目类型"):
        _apply_operations(request, [operation])


def test_topic_inserts_history_and_preserves_same_day_order_and_operation_ids():
    request = _timeline_request(D3, D3, D1, D2)
    plan = _add_entry([4], "计划每月共读")
    plan["entry"].update(kind="plan", resolution="open")
    result = _apply_operations(request, [
        _add_entry([1, 2], "确认参与成员"), _add_entry([3], "发起活动"),
        _add_entry([4], "确定地点"), plan,
    ], {"text": "已确定成员并开始共读", "source_entries": [{"operation_id": 1}, {"entry_id": 2}]})
    entries = result.document.entries
    assert [e.statement for e in entries] == [
        "发起活动", "确定书目", "确定地点", "计划每月共读", "确认参与成员", "开始共读",
    ]
    assert entries[4].source_turn_ids == ("turn-1", "turn-2")
    assert entries[4].evidence_quotes == ("原话1", "原话2")
    assert result.operations[0].entry == entries[4]
    assert result.document.current_state.source_entry_ids == (entries[4].entry_id, "last")
    assert len(set(e.entry_id for e in entries)) == 6
    assert len(result.card_ids) == 4


def test_topic_evidence_only_preserves_content_and_cannot_overwrite_a_second_time():
    request = _timeline_request(D4)
    operation = dict(_add_entry([1], ""), kind="merge_evidence", target_entry_id=1, entry=None)
    result = _apply_operations(request, [operation])
    assert result.is_evidence_only and result.operations[0].kind is TopicOperationKind.MERGE_EVIDENCE
    assert result.document.entries[0].source_turn_ids == ("old", "turn-1")
    assert result.document.entries[0].acquire_time == D2
    with pytest.raises(TopicOutputError, match="重复"):
        _apply_operations(request, [operation, operation])
    with pytest.raises(TopicOutputError, match="仅补证"):
        _apply_operations(request, [dict(operation, entry={"statement": "改写"})])


def test_topic_rejects_wrong_dates_missing_sources_and_invalid_references():
    request = _timeline_request(D1, D2)
    with pytest.raises(TopicOutputError, match="跨越多个获知日"):
        _apply_operations(request, [_add_entry([1, 2], "两天")])
    with pytest.raises(TopicOutputError, match="覆盖每张"):
        _apply_operations(request, [dict(_add_entry([1, 2], "遗漏"), source_refs=[1])])
    operations = [_add_entry([1], "第一天"), _add_entry([2], "第二天")]
    for number in (0, 3, True):
        with pytest.raises(TopicOutputError, match="operation_id"):
            _apply_operations(request, operations, {"text": "无效", "source_entries": [{"operation_id": number}]})
    operations[0]["entry"]["acquire_time"] = D4.isoformat()
    with pytest.raises(TopicOutputError, match="acquire_time"):
        _apply_operations(request, operations)
