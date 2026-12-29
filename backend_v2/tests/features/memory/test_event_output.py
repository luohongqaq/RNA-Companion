"""验证事件输出解析、两分支合并、证据回填与三次纠错循环。"""

import json
from dataclasses import replace
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock

import pytest

from contracts.character import CharacterProfile
from contracts.conversation import SourceMessage, TurnSource, WindowSource
from features.memory.domain.event.card import CardActor, CardEvent, CardPlan, EventCard, PublishedEventCard
from features.memory.domain.event.delta import EventDeltaKind
from features.memory.domain.event.extraction import EventOutputError
from features.memory.domain.event.generation import EventInput
from features.memory.domain.event.progress import EventJobProgress
from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.generation_input import WindowContext
from features.memory.domain.job import LLM_OUTPUT_ATTEMPTS_EXHAUSTED, ClaimedMemoryJob, MemoryTaskKind
from features.memory.production.event.generator import EventGenerator
from features.memory.production.event.input_processor import EventInputProcessor
from features.memory.production.event.output_parser import EventOutputParser
from features.memory.writer import MemoryWriter
from shared.llm import LlmResponse, LlmUsage


def _msg(msg_id: str, turn_id: str, role: str, content: str, day: date, minute: int) -> SourceMessage:
    return SourceMessage(
        message_id=msg_id, turn_id=turn_id, message_seq=1 if role == "user" else 2,
        role=role, content=content, visual=None,
        created_at=datetime(day.year, day.month, day.day, 9, minute, tzinfo=timezone.utc),
        local_date=day,
    )


def _turn(turn_id: str, seq: int, user_text: str, reply_text: str, day: date) -> TurnSource:
    return TurnSource(
        turn_id=turn_id, window_id="w1", turn_seq=seq, input_version=1,
        user_messages=(_msg(f"{turn_id}-u", turn_id, "user", user_text, day, seq * 2),),
        accepted_reply=_msg(f"{turn_id}-a", turn_id, "character", reply_text, day, seq * 2 + 1),
    )


def _request(*, same_day_cards: tuple[PublishedEventCard, ...] = ()):
    day = date(2026, 8, 12)
    turns = (
        _turn("t1", 1, "相册分类确实完成了", "太好了", day),
        _turn("t2", 2, "年份目录按拍摄年份建的", "这样挺清晰", day),
        _turn("t3", 3, "刚才说错了，实际是102张", "我记下102张", day),
        _turn("t4", 4, "今天建了人物索引", "厉害", day),
        _turn("t5", 5, "打算8月30日前补完标签", "我提醒你", day),
    )
    event_input = EventInput(
        window_id="w1", conversation_id="conv1", character_id="c1", acquire_date=day,
        profile=CharacterProfile(name="绊", user_appellation="哥哥", card="角色卡", system_prompt="系统"),
        window_context=WindowContext(turns, (), None, None),
        source_window_ids=("w1",),
        same_day_cards=same_day_cards,
    )
    return EventInputProcessor.build_event_request(event_input)


def _published_card() -> PublishedEventCard:
    day = date(2026, 8, 12)
    card = EventCard(
        card_id="card_album", character_id="c1", name="相册整理",
        events=(
            CardEvent(actor=CardActor.USER, statement="已完成相册分类", acquire_time=day,
                         source_turn_ids=("old-t1",), evidence_quotes=("分类完了",)),
            CardEvent(actor=CardActor.USER, statement="该次备份有120张照片", acquire_time=day,
                         source_turn_ids=("old-t2",), evidence_quotes=("备份120张",)),
            CardEvent(actor=CardActor.USER, statement="已建立年份目录", acquire_time=day,
                         source_turn_ids=("old-t3",), evidence_quotes=("建了年份目录",)),
        ),
    ).fill_entry_ids()
    return PublishedEventCard(
        card_id=card.card_id, revision=1, content_hash=card.content_hash(),
        card=card, acquire_date=day,
    )


@pytest.mark.parametrize("content", [
    '{"event_cards":[]}', '{"event_cards":[],"selection_notes":{},"extra":[]}',
    '{"event_cards":[],"event_cards":[],"selection_notes":[]}',
])
def test_event_rejects_bad_output(content):
    with pytest.raises(EventOutputError):
        EventOutputParser.parse_event(content, _request())


def test_parse_event_creates_and_keeps_selection_notes():
    req = _request()
    payload = {
        "selection_notes": [
            {"item": "累了", "decision": "exclude", "reason": "只是情绪状态", "source_turn_ids": [1]},
        ],
        "event_cards": [{
            "card_ref": None, "acquire_date": "2026-08-12", "name": "人物索引",
            "events": [{
                "entry_ref": None, "corrects_entry_ref": None, "actor": "user",
                "statement": "建好了人物索引。", "acquire_time": "2026-08-12",
                "occurrence_time": "2026-08-12", "source_turn_ids": [4],
            }],
            "plans": [{
                "entry_ref": None, "corrects_entry_ref": None, "actor": "user",
                "statement": "打算补完标签。", "acquire_time": "2026-08-12",
                "target_time": "2026-08-30", "source_turn_ids": [5],
            }],
            "forgetfulness": 0,
        }],
    }
    extraction = EventOutputParser.parse_event(json.dumps(payload, ensure_ascii=False), req)
    assert extraction.card_changes[0].base is None
    result = extraction.apply_to_base_cards(req)
    assert result == extraction.apply_to_base_cards(req)
    assert len(result.selection_notes) == 1
    assert result.selection_notes[0].decision == "exclude"
    assert result.selection_notes[0].source_turn_ids == ("t1",)
    assert len(result.cards) == 1
    item = result.cards[0]
    assert item.delta_kind is EventDeltaKind.CREATE
    assert item.card.forgetfulness == 0
    assert item.card.events[0].source_turn_ids == ("t4",)
    assert item.card.events[0].evidence_quotes == ("今天建了人物索引",)
    assert item.card.plans[0].target_time == date(2026, 8, 30)


def test_parse_event_evidence_only_keeps_content_hash():
    base = _published_card()
    req = _request(same_day_cards=(base,))
    payload = {
        "selection_notes": [],
        "event_cards": [{
            "card_ref": 1, "acquire_date": "2026-08-12", "name": "相册整理",
            "events": [{"entry_ref": 1, "source_turn_ids": [1]}],
            "plans": [], "forgetfulness": 1,
        }],
    }
    extraction = EventOutputParser.parse_event(json.dumps(payload, ensure_ascii=False), req)
    assert extraction.card_changes[0].event_changes[0].source_turn_ids == ("t1",)
    result = extraction.apply_to_base_cards(req)
    item = result.cards[0]
    assert item.delta_kind is EventDeltaKind.EVIDENCE_ONLY
    assert item.card.content_hash() == base.content_hash
    assert item.card.events[0].source_turn_ids == ("old-t1", "t1")
    assert item.card.events[0].evidence_quotes == ("分类完了", "相册分类确实完成了")
    assert len(item.card.events) == 3
    assert base.card.events[0].source_turn_ids == ("old-t1",)

    # 同一原文已经补过证据，重放时不能再产生一条增量。
    updated = PublishedEventCard(item.card.card_id, 1, base.content_hash, item.card, base.acquire_date)
    retry = _request(same_day_cards=(updated,))
    assert not EventOutputParser.parse_event(json.dumps(payload), retry).apply_to_base_cards(retry).cards

    # 即使证据完全重复，淡忘属性的变化仍应保留。
    payload["event_cards"][0]["forgetfulness"] = 0
    result = EventOutputParser.parse_event(json.dumps(payload), retry).apply_to_base_cards(retry)
    assert result.cards[0].card == replace(item.card, forgetfulness=0)
    assert result.cards[0].delta_kind is None
    assert result.cards[0].changed_entry_ids == ()


@pytest.mark.parametrize("old_value", [0, 1])
def test_apply_to_base_cards_keeps_only_changed_forgetfulness(old_value):
    base = _published_card()
    base = replace(base, card=replace(base.card, forgetfulness=old_value))
    req = _request(same_day_cards=(base,))
    assert req.payload["SAME_DAY_EVENT_CARDS"][0]["forgetfulness"] == old_value
    change = {
        "card_ref": 1, "acquire_date": req.acquire_date.isoformat(),
        "events": [], "plans": [], "forgetfulness": 1 - old_value,
    }
    payload = {"selection_notes": [], "event_cards": [change]}
    result = EventOutputParser.parse_event(json.dumps(payload), req).apply_to_base_cards(req)
    item, = result.cards
    assert item.card == replace(base.card, forgetfulness=1 - old_value)
    assert item.card.content_hash() == base.content_hash
    assert item.delta_kind is None
    assert item.changed_entry_ids == ()

    change["forgetfulness"] = old_value
    assert not EventOutputParser.parse_event(json.dumps(payload), req).apply_to_base_cards(req).cards


@pytest.mark.parametrize("change", [{"name": "新卡", "forgetfulness": 0}, {"card_ref": 1}])
def test_parse_event_rejects_empty_card_without_an_attribute_update(change):
    req = _request(same_day_cards=(_published_card(),))
    payload = {"selection_notes": [], "event_cards": [{**change, "acquire_date": req.acquire_date.isoformat()}]}
    with pytest.raises(EventOutputError, match="事件或计划"):
        EventOutputParser.parse_event(json.dumps(payload), req)


def test_parse_event_updates_details_appends_and_corrects():
    base = _published_card()
    req = _request(same_day_cards=(base,))
    payload = {
        "selection_notes": [],
        "event_cards": [{
            "card_ref": 1, "acquire_date": "2026-08-12", "name": "相册整理",
            "events": [
                {"entry_ref": 3, "statement": "已按拍摄年份建立年份目录。", "source_turn_ids": [2]},
                {"entry_ref": None, "corrects_entry_ref": 2, "actor": "user",
                 "statement": "该次备份实际是102张照片。", "acquire_time": "2026-08-12",
                 "occurrence_time": None, "source_turn_ids": [3]},
                {"entry_ref": None, "corrects_entry_ref": None, "actor": "user",
                 "statement": "给相册建了人物索引。", "acquire_time": "2026-08-12",
                 "occurrence_time": "2026-08-12", "source_turn_ids": [4]},
            ],
            "plans": [], "forgetfulness": 1,
        }],
    }
    extraction = EventOutputParser.parse_event(json.dumps(payload, ensure_ascii=False), req)
    result = extraction.apply_to_base_cards(req)
    item = result.cards[0]
    assert item.delta_kind is EventDeltaKind.UPDATE
    assert item.card.events[2].statement == "已按拍摄年份建立年份目录。"
    assert item.card.events[2].entry_id == base.card.events[2].entry_id
    assert item.card.events[3].corrects_entry_id == base.card.events[1].entry_id
    assert item.card.events[4].statement == "给相册建了人物索引。"
    assert base.card.events[1].entry_id not in {e.entry_id for e in item.card.collect_visible_entries()}


def test_parse_event_rejects_cross_card_correction_and_bad_refs():
    base = _published_card()
    other = EventCard(
        card_id="card_other", character_id="c1", name="另一件事",
        plans=(CardPlan(actor=CardActor.USER, statement="另一条", acquire_time=date(2026, 8, 12),
                        source_turn_ids=("old-t9",), evidence_quotes=("别的",)),),
    ).fill_entry_ids()
    other_pub = PublishedEventCard(
        card_id=other.card_id, revision=1, content_hash=other.content_hash(),
        card=other, acquire_date=date(2026, 8, 12),
    )
    req = _request(same_day_cards=(base, other_pub))
    payload = {
        "selection_notes": [],
        "event_cards": [{
            "card_ref": 1, "acquire_date": "2026-08-12", "name": "相册整理",
            "events": [{
                "entry_ref": None, "corrects_entry_ref": 4, "actor": "user",
                "statement": "跨卡更正", "acquire_time": "2026-08-12",
                "occurrence_time": None, "source_turn_ids": [99],
            }],
            "plans": [], "forgetfulness": 1,
        }],
    }
    with pytest.raises(EventOutputError, match="更正目标"):
        EventOutputParser.parse_event(json.dumps(payload), req)
    payload["event_cards"][0]["events"][0]["corrects_entry_ref"] = None
    with pytest.raises(EventOutputError, match="回合编号"):
        EventOutputParser.parse_event(json.dumps(payload), req)


def test_event_reports_precise_positions_for_wrong_day_and_duplicate_updates():
    req = _request(same_day_cards=(_published_card(),))
    payload = {"selection_notes": [], "event_cards": [{
        "card_ref": 1, "acquire_date": "2026-08-12", "events": [
            {"entry_ref": 1, "source_turn_ids": [1]},
            {"entry_ref": 1, "source_turn_ids": [2]},
            {"actor": "user", "statement": "整理相册", "source_turn_ids": [3], "acquire_time": "2026-08-13"},
        ],
    }]}
    with pytest.raises(EventOutputError) as caught:
        EventOutputParser.parse_event(json.dumps(payload), req)
    duplicate, wrong_day = caught.value.errors
    assert "event_cards[0]：events[1]" in duplicate and "重复" in duplicate
    assert "event_cards[0]：events[2]" in wrong_day and "acquire_time" in wrong_day


def test_plan_update_keeps_omitted_date_and_clears_explicit_null():
    base = _published_card()
    plan = CardPlan(
        actor=CardActor.USER, statement="准备补标签", acquire_time=base.acquire_date,
        source_turn_ids=("old",), evidence_quotes=("准备补标签",), target_time=date(2026, 8, 30),
    )
    card = replace(base.card, plans=(plan,), forgetfulness=0).fill_entry_ids()
    req = _request(same_day_cards=(replace(base, card=card, content_hash=card.content_hash()),))
    update = {"entry_ref": 4, "source_turn_ids": [5]}
    payload = {"selection_notes": [], "event_cards": [{
        "card_ref": 1, "acquire_date": "2026-08-12", "plans": [update],
    }]}
    result = EventOutputParser.parse_event(json.dumps(payload), req).apply_to_base_cards(req).cards[0]
    assert result.card.plans[0].target_time == plan.target_time
    assert result.card.forgetfulness == 0
    assert result.delta_kind is EventDeltaKind.EVIDENCE_ONLY

    update["target_time"] = None
    result = EventOutputParser.parse_event(json.dumps(payload), req).apply_to_base_cards(req).cards[0]
    assert result.card.plans[0].target_time is None
    assert result.card.events == card.events
    assert result.changed_entry_ids == (card.plans[0].entry_id,)
    assert result.delta_kind is EventDeltaKind.UPDATE


async def test_event_generator_retries_and_exhausts_after_three_attempts():
    day = date(2026, 8, 12)
    source = WindowSource("conv1", (_turn("t1", 1, "开始做实验", "加油", day),), None)
    store = AsyncMock()
    store.read_pending_event_windows.return_value = ("w1",)
    store.read_same_day_event_cards.return_value = ()
    writer = AsyncMock(spec=MemoryWriter)
    bad = LlmResponse("m", "{", finish_reason="length", usage=LlmUsage(10, 5))
    good = LlmResponse("m", json.dumps({"selection_notes": [], "event_cards": []}), usage=LlmUsage(12, 8))
    writer.write.side_effect = [bad, good]

    processor = EventInputProcessor(
        store, AsyncMock(return_value=None), AsyncMock(return_value=source),
        AsyncMock(return_value=CharacterProfile("绊", "哥哥", "角色卡", "系统")),
    )
    generator = EventGenerator(
        processor, EventOutputParser(), AsyncMock(),
        writer=writer, review_writer=AsyncMock(), append_usage=store.append_memory_usage, generation_count=1,
    )
    job = ClaimedMemoryJob("j1", MemoryTaskKind.EXTRACT_EVENTS, "c1", "w1", "generate", 1, EventJobProgress(acquire_date=day))
    progress = await generator.generate(MemoryJobExecutionContext(job))
    assert progress.cards is None and progress.candidates == (good.content,)
    assert writer.write.await_count == 2
    assert "PREVIOUS_ERRORS" in writer.write.await_args_list[1].args[0][-1].content

    writer.write.reset_mock()
    writer.write.side_effect = [bad, bad, bad]
    with pytest.raises(EventOutputError) as exc:
        await generator.generate(MemoryJobExecutionContext(job))
    assert exc.value.error_type == LLM_OUTPUT_ATTEMPTS_EXHAUSTED
    assert writer.write.await_count == 3
