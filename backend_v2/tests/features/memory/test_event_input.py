"""验证事件提取取材、同日卡读取、编号表隔离与基线快照。"""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from contracts.character import CharacterProfile
from contracts.conversation import InheritedSource, SealedWindowFacts, SourceMessage, TurnSource, WindowSource
from features.memory import migrate
from features.memory.domain.event.card import CardActor, CardEvent, EventCard
from features.memory.domain.event.generation import EventNumbering, EventReviewSource
from features.memory.domain.job import MemoryTaskKind
from features.memory.production.event.input_processor import EventInputProcessor
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import MemoryDocumentVersionRow, MemoryEventCardRow
from features.memory.window_task_builder import EventTaskBuilder
from infrastructure.sqlite import open_sqlite


def make_msg(msg_id: str, turn_id: str, seq: int, role: str, content: str, day: date, minute: int = 0) -> SourceMessage:
    created = datetime(day.year, day.month, day.day, 10, minute, tzinfo=timezone.utc)
    return SourceMessage(
        message_id=msg_id, turn_id=turn_id, message_seq=seq, role=role,
        content=content, visual=None, created_at=created, local_date=day,
    )


def make_turn(window_id: str, turn_id: str, seq: int, day: date, minute: int = 0) -> TurnSource:
    return TurnSource(
        turn_id=turn_id, window_id=window_id, turn_seq=seq, input_version=1,
        user_messages=(make_msg(f"{turn_id}-u", turn_id, 1, "user", f"{turn_id} 用户", day, minute),),
        accepted_reply=make_msg(f"{turn_id}-a", turn_id, 2, "character", f"{turn_id} 回复", day, minute + 1),
    )


async def _insert_card(
    database, card: EventCard, acquire_date: date, *, state: str = "staged", revision: int = 1,
) -> None:
    now = datetime(acquire_date.year, acquire_date.month, acquire_date.day, 12, 0, tzinfo=timezone.utc)
    filled = card.fill_entry_ids()
    digest = filled.content_hash()
    async with database.transaction() as session:
        session.add(MemoryEventCardRow(
            card_id=filled.card_id, character_id=filled.character_id, name=filled.name,
            state=state, current_revision=revision, content_hash=digest, forgetfulness=1,
            created_at=now, updated_at=now, acquire_date=acquire_date,
        ))
        session.add(MemoryDocumentVersionRow(
            document_id=filled.card_id, revision=revision, kind="event", parent_revision=None,
            content_hash=digest, document_json=filled.to_json(), format_version=filled.format_version,
            created_at=now,
        ))


async def test_event_input_merges_pending_windows_and_isolates_background_messages(tmp_path):
    day1 = date(2026, 8, 12)
    day0 = date(2026, 8, 11)
    t1 = datetime(2026, 8, 12, 11, 0, tzinfo=timezone.utc)
    t2 = t1 + timedelta(minutes=10)

    builder = EventTaskBuilder()
    f1 = SealedWindowFacts(
        window_id="w1", conversation_id="conv1", character_id="c1",
        predecessor_window_id="w0", sealed_at=t1, through_turn_seq=2,
        complete_count=2, turn_total=2, attribution_dates=(day0, day1),
    )
    f2 = SealedWindowFacts(
        window_id="w2", conversation_id="conv1", character_id="c1",
        predecessor_window_id="w1", sealed_at=t2, through_turn_seq=1,
        complete_count=1, turn_total=1, attribution_dates=(day1,),
    )
    pred_turn = make_turn("w0", "t0", 1, day0, 0)
    w1_source = WindowSource(
        conversation_id="conv1",
        turns=(make_turn("w1", "t_prev", 1, day0, 5), make_turn("w1", "t1", 2, day1, 10)),
        inherited=InheritedSource(predecessor_window_id="w0", through_seq=1, complete_turns=(pred_turn,)),
    )
    w2_source = WindowSource(
        conversation_id="conv1",
        turns=(make_turn("w2", "t2", 1, day1, 20),),
        inherited=InheritedSource(predecessor_window_id="w1", through_seq=2, complete_turns=w1_source.turns),
    )
    sources = {"w1": w1_source, "w2": w2_source}

    async def read_window(window_id: str, character_id: str) -> WindowSource | None:
        return sources.get(window_id)

    profile = CharacterProfile(name="绊", user_appellation="哥哥", card="角色卡", system_prompt="系统提示")
    day1_card = EventCard(
        card_id="card_day1", character_id="c1", name="考研准备",
        events=(CardEvent(
            actor=CardActor.USER, statement="决定考研", acquire_time=day1,
            source_turn_ids=("old-t1",), evidence_quotes=("我要考研",),
        ),),
    )
    other_day_card = EventCard(
        card_id="card_day0", character_id="c1", name="昨日事项",
        events=(CardEvent(
            actor=CardActor.USER, statement="旧进展", acquire_time=day0,
            source_turn_ids=("old-t0",), evidence_quotes=("昨天的事",),
        ),),
    )
    discarded_card = EventCard(
        card_id="card_discarded", character_id="c1", name="废弃卡",
        events=(CardEvent(
            actor=CardActor.USER, statement="已废弃", acquire_time=day1,
            source_turn_ids=("old-t2",), evidence_quotes=("不要了",),
        ),),
    )

    async with open_sqlite(tmp_path / "event_input.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        await _insert_card(database, day1_card, day1)
        await _insert_card(database, other_day_card, day0)
        await _insert_card(database, discarded_card, day1, state="discarded")

        tasks1 = builder.build_tasks(f1)
        tasks2 = builder.build_tasks(f2)
        await store.register_window_tasks(builder.registration_for(f1), tasks1)
        await store.register_window_tasks(builder.registration_for(f2), tasks2)

        # w1 day1 退避后，w2 day1 领取时应同时补提 w1 day1。
        claimed_w1 = await store.claim_memory_job(tasks1[1].job_id, frozenset({MemoryTaskKind.EXTRACT_EVENTS}))
        assert claimed_w1 is not None
        from shared.errors import TemporaryFailure
        from shared.jobs import JobFailure
        await store.fail_memory_job(
            claimed_w1.job_id, claimed_w1.attempt, JobFailure.from_exception(TemporaryFailure("retry")),
        )
        claimed_w2 = await store.claim_memory_job(tasks2[0].job_id, frozenset({MemoryTaskKind.EXTRACT_EVENTS}))
        assert claimed_w2 is not None

        processor = EventInputProcessor(
            store, AsyncMock(return_value=None), read_window, AsyncMock(return_value=profile),
        )
        event_input = await processor.prepare_event(claimed_w2)
        request = processor.build_event_request(event_input)

        # 合并 w1 和 w2 当日轮，排除 day0 背景轮。
        assert request.source_window_ids == ("w1", "w2")
        assert [t["turn"] for t in request.payload["WINDOW_TURNS"]] == [1, 2]
        assert request.numbering.turn_ids == ("t1", "t2")
        # 背景材料不进可引用编号表。
        inherited = request.payload["INHERITED_CONTEXT"]
        assert inherited is not None
        assert "earlier_date_turns" in inherited and "complete_turns" in inherited
        assert "t_prev" not in request.numbering.turn_ids
        assert "t0" not in request.numbering.turn_ids
        # 只读同日未废弃正式卡，并记录每条来源回合到基线。
        same_day = request.payload["SAME_DAY_EVENT_CARDS"]
        assert len(same_day) == 1
        assert same_day[0]["card_ref"] == 1 and same_day[0]["name"] == "考研准备"
        assert same_day[0]["events"][0]["entry_ref"] == 1
        assert len(request.candidate_baselines) == 1
        baseline = request.candidate_baselines[0]
        assert baseline.card_id == "card_day1" and baseline.revision == 1
        assert baseline.entry_sources[0][1] == ("old-t1",)
        # 称呼随审核快照持久化（不存生成提示词），审核恢复后独立渲染审核提示词。
        assert request.user_appellation == "哥哥"
        stored = request.review_source().to_json()
        assert "system_prompt" not in stored
        restored = EventReviewSource.from_json(stored)
        assert restored.user_appellation == "哥哥"
        review_request = EventInputProcessor.build_review_request(restored, ('{"selection_notes":[],"event_cards":[]}',))
        assert "你是事件卡合稿编辑" in review_request.system_prompt
        assert "你是对话事件提取员" not in review_request.system_prompt
        assert "哥哥" in review_request.system_prompt
        assert "{{ user_name }}" not in review_request.system_prompt
        feedback = EventInputProcessor.build_correction_feedback(("JSON 无效",))
        assert "纠正上次输出" in feedback and "JSON 无效" in feedback


def test_event_numbering_roundtrip_and_bounds():
    numbering = EventNumbering.build(
        turn_ids=("t1", "t2", "t1"), card_ids=("c1",), entry_ids=("e1", "e2"),
    )
    assert numbering.turn_number("t2") == 2
    assert numbering.turn_id(1) == "t1"
    assert numbering.card_id(1) == "c1"
    assert numbering.entry_id(2) == "e2"
    with pytest.raises(ValueError):
        numbering.turn_id(3)
    with pytest.raises(ValueError):
        numbering.card_id(True)
