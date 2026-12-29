"""验证事件卡片的条目校验、标识、渲染、指纹与存量读取。"""

from datetime import date
from uuid import NAMESPACE_URL, uuid5

import pytest

from features.memory.domain.event.card import (
    CardActor, CardEvent, CardPlan, EventCard,
)
from shared.errors import StoredPayloadError


def event(
    statement: str = "一起把跨天事件合并修好了。",
    *,
    acquire: date = date(2026, 1, 3),
    occurrence: date | None = date(2026, 1, 2),
    entry_id: str | None = "e1",
    corrects: str | None = None,
    messages: tuple[str, ...] = ("m1",),
    quotes: tuple[str, ...] = ("合并那块交给我",),
) -> CardEvent:
    """造一条进展。"""
    return CardEvent(
        actor=CardActor.USER,
        statement=statement,
        acquire_time=acquire,
        occurrence_time=occurrence,
        source_turn_ids=messages,
        evidence_quotes=quotes,
        entry_id=entry_id,
        corrects_entry_id=corrects,
    )


def plan(
    statement: str = "下周补一版文档。",
    *,
    entry_id: str | None = "p1",
    target: date | None = date(2026, 1, 10),
) -> CardPlan:
    """造一条计划。"""
    return CardPlan(
        actor=CardActor.CHARACTER,
        statement=statement,
        acquire_time=date(2026, 1, 3),
        target_time=target,
        source_turn_ids=("m2",),
        evidence_quotes=("我下周写文档",),
        entry_id=entry_id,
    )


def card(**overrides) -> EventCard:
    """造一张卡片。"""
    fields = {
        "card_id": "card1",
        "character_id": "c1",
        "name": "跨天事件合并",
        "events": (event(),),
        "plans": (plan(),),
        "context": "RNA Companion 的对话记忆层",
    }
    fields.update(overrides)
    return EventCard(**fields)


def test_a_card_keeps_its_entries_and_context():
    document = card()

    assert document.name == "跨天事件合并"
    assert document.context == "RNA Companion 的对话记忆层"
    assert document.forgetfulness == 1
    assert len(document.collect_entries()) == 2
    assert document.events[0].occurrence_time == date(2026, 1, 2)
    assert document.plans[0].target_time == date(2026, 1, 10)


def test_json_round_trip_keeps_the_card():
    document = card()

    stored = document.to_json()
    assert stored["events"] == [item.to_json() for item in document.events]
    assert stored["plans"] == [item.to_json() for item in document.plans]
    restored = EventCard.from_stored(stored)

    assert restored == document
    assert restored.content_hash() == document.content_hash()


@pytest.mark.parametrize("overrides", [
    {"name": "   "},
    {"events": (), "plans": ()},
    {"forgetfulness": 2},
    {"events": (plan(),)},
    {"plans": (event(),)},
])
def test_a_card_rejects_invalid_shape(overrides):
    with pytest.raises(ValueError):
        card(**overrides)


@pytest.mark.parametrize("overrides", [
    {"source_turn_ids": ()},
    {"source_turn_ids": ("m1", "m1")},
    {"evidence_quotes": ()},
    {"evidence_quotes": ("  ",)},
    {"acquire_time": None},
    {"occurrence_time": "2026-01-02"},
])
def test_an_entry_rejects_invalid_fields(overrides):
    fields = {
        "actor": CardActor.USER,
        "statement": "一起把跨天事件合并修好了。",
        "acquire_time": date(2026, 1, 3),
        "source_turn_ids": ("m1",),
        "evidence_quotes": ("合并那块交给我",),
    }
    fields.update(overrides)
    with pytest.raises(ValueError):
        CardEvent(**fields)


def test_an_entry_cannot_correct_itself():
    with pytest.raises(ValueError):
        event(entry_id="e1", corrects="e1")


def test_a_correction_must_point_inside_the_card():
    with pytest.raises(ValueError):
        card(events=(event(corrects="missing"),))


def test_entry_ids_must_be_unique():
    with pytest.raises(ValueError):
        card(events=(event(), event(entry_id="e1")))


def test_missing_entry_ids_are_filled_by_position_and_stay_stable():
    document = card(
        events=(event(entry_id=None), event(statement="又被提起一次。", entry_id=None)),
    )

    filled = document.fill_entry_ids()

    assert [item.entry_id for item in filled.events] == [
        document.build_entry_id("event", 0), document.build_entry_id("event", 1),
    ]
    assert filled.fill_entry_ids() == filled
    assert document.build_entry_id("event", 0) != document.build_entry_id("plan", 0)
    assert filled.events[0].entry_id == str(uuid5(NAMESPACE_URL, f"{document.card_id}:event:0"))


def test_corrected_entries_leave_the_visible_body():
    corrected = event(statement="旧说法。", entry_id="e0")
    current = event(statement="新说法。", entry_id="e2", corrects="e0")
    document = card(events=(corrected, current), plans=())

    assert [item.statement for item in document.collect_visible_entries()] == ["新说法。"]
    assert "旧说法。" not in document.render_index_text()
    assert document.render_index_text().startswith("跨天事件合并")


def test_the_hash_covers_the_body_but_not_the_evidence():
    document = card()

    renamed = card(name="跨天事件合并与去重")
    assert renamed.content_hash() != document.content_hash()

    more_evidence = card(events=(event(quotes=("合并那块交给我", "顺便把去重也做了")),))
    assert more_evidence.content_hash() == document.content_hash()

    assert card(plans=()).content_hash() != document.content_hash()


def test_a_stored_card_that_does_not_parse_is_reported():
    document = card().to_json()

    for broken in (
        {key: value for key, value in document.items() if key != "card_id"},
        {**document, "events": [{"actor": "everyone"}]},
        {**document, "events": [{"actor": "user", "statement": "好。",
                                   "acquire_time": "不是日期",
                                   "source_turn_ids": ["m1"],
                                   "evidence_quotes": ["原话"]}]},
        {**document, "extra": "x"},
        {**document, "events": "not a list"},
        {**document, "events": [{**document["events"][0], "tone": "轻"}]},
    ):
        with pytest.raises(StoredPayloadError):
            EventCard.from_stored(broken)


def test_an_entry_reads_itself_back_from_stored_json():
    event_item = event()
    plan_item = plan()

    assert CardEvent.from_stored(event_item.to_json()) == event_item
    assert CardPlan.from_stored(plan_item.to_json()) == plan_item

    with pytest.raises(ValueError):
        CardEvent.from_stored({**event_item.to_json(), "target_time": None})
    with pytest.raises(ValueError):
        CardPlan.from_stored({**plan_item.to_json(), "occurrence_time": None})


def test_actor_labels_are_rendered_in_chinese():
    assert CardActor.USER.label == "对方"
    assert CardActor.CHARACTER.label == "我"
    assert CardActor.OTHER.label == "其他人"
