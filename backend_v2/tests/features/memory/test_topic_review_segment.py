"""覆盖主题审核、返工与按日块局部分段的恢复边界。"""

import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.job import ClaimedMemoryJob, MemoryTaskKind, memory_task_state_machine
from features.memory.domain.llm_progress import LlmCallProgress
from features.memory.domain.topic.document import (
    TopicCurrentState, TopicEntryKind, TopicPlanResolution, TopicSegment,
)
from features.memory.domain.topic.generation import TopicInput, TopicOutputError
from features.memory.domain.topic.progress import TopicJobProgress
from features.memory.domain.topic.segmentation import TopicSegmentWindow
from features.memory.production.topic.generator import TopicGenerator
from features.memory.production.topic.input_processor import TopicInputProcessor
from features.memory import migrate
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import MemoryEventDeltaRow, MemoryJobRow
from features.memory.production.topic.output_parser import TopicOutputParser
from infrastructure.sqlite import open_sqlite
from shared.errors import PermanentFailure, StoredPayloadError, TemporaryFailure
from shared.jobs import JobFailure
from shared.time import BackendTime
from shared.llm import LlmResponse
from .test_topic_job import _insert_delta
from .test_topic_generation import D1, D2, D3, D4, _add_entry, _apply_operations, _timeline_request, _card
from features.memory.domain.event.card import CardState
from features.memory.domain.event.retrieval import StoredEventCardRecord


def _progress(day=D2):
    request = replace(_timeline_request(day), delta_ids=("d",), delta_ids_by_card={"card-1": ("d",)})
    app = _apply_operations(request, [_add_entry([1], "确定书目")])
    return TopicJobProgress(
        delta_ids=("d",), card_ids=("card-1",), review_source=request.review_source(), applications=(app,),
    )


def _context(stage, progress, saved=None):
    job = ClaimedMemoryJob("j", MemoryTaskKind.CONSOLIDATE_TOPIC, "c1", "w", stage, 1, progress, saved)
    return MemoryJobExecutionContext(job)


def _generator():
    return TopicGenerator(
        TopicInputProcessor(AsyncMock(), AsyncMock()), TopicOutputParser(), AsyncMock(),
        writer=AsyncMock(), review_writer=AsyncMock(), append_usage=AsyncMock(return_value=True),
    )


def _review(decision, *changes):
    return json.dumps({"decision": decision, "reason": "核对原始卡片", "changes": changes})


def _segment(end=None, refs=()):
    return {
        "cut_end_date": end.isoformat() if end else None, "segment_title": "共读",
        "topic_identity": "读书会", "current_state": {"text": "确认", "source_entry_ids": refs} if refs else None,
    }


def _layout(*items):
    return json.dumps({"segments": items})


def _history(size):
    base = _timeline_request(D1).related_topics["book"].document
    entries = tuple(replace(base.entries[0], entry_id=f"e{i}", acquire_time=D1 + timedelta(days=2 * i))
                    for i in range(size))
    return replace(base, entries=entries, current_state=TopicCurrentState("开始", (entries[-1].entry_id,)))


@pytest.mark.parametrize("offset,extra", [(-1, {0}), (0, {0}), (1, {0, 1}), (5, {2}), (6, set()), (22, set())])
def test_seven_days_plus_only_relevant_neighbors(offset, extra):
    doc = _history(10)
    published = replace(_timeline_request(D1).related_topics["book"], document=doc)
    records = []
    for cid, day in (("a", D1 + timedelta(days=offset)), ("unrelated", D1 + timedelta(days=4))):
        card = _card(cid, "活动", "准备", day, cid, "原话")
        records.append(StoredEventCardRecord(cid, "c1", 1, card.content_hash(), CardState.STAGED, None, day, card))
    source = TopicInput("c1", "哥哥", (), tuple(records), (), {"a": ("book",)}, {"book": published})
    selected = source.select_topic_entries(published)
    assert selected == tuple(doc.entries[i] for i in sorted(set(range(3, 10)) | extra))


async def test_duplicate_add_becomes_evidence_and_skips_segment():
    progress = _progress()
    generator = _generator()
    replacement = {
        "kind": "merge_evidence", "target_entry_id": 1, "entry": None,
        "event_card_ids": [1], "source_refs": [1],
    }
    change = {"application_id": 1, "operation_id": 1, "operation": replacement}
    generator.review_writer.write.side_effect = [
        LlmResponse("m", _review("correct", dict(change, operation_id=99))),
        LlmResponse("m", _review("correct", change)),
    ]
    reviewed = await generator.review(_context("review", progress))
    assert generator.review_writer.write.await_count == 2
    assert "operation_id" in generator.review_writer.write.await_args.args[0][-1].content
    app = reviewed.applications[0]
    assert app.is_evidence_only and len(app.document.entries) == 2
    assert app.document.entries[0].source_turn_ids == ("old", "turn-1")
    assert await generator.segment(_context("segment", reviewed)) == reviewed
    generator.writer.write.assert_not_awaited()


async def test_reject_once_then_stop_before_segment():
    progress = _progress(D3)
    generator = _generator()
    generator.review_writer.write.return_value = LlmResponse("m", _review("regenerate"))
    rejected = await generator.review(_context("review", progress))
    assert memory_task_state_machine.after_stage(MemoryTaskKind.CONSOLIDATE_TOPIC, "review", rejected)[0] == "generate"
    restored = TopicJobProgress.from_json(json.loads(json.dumps(rejected.to_json())))
    payload = generator.input_processor.build_regeneration_request(restored).payload
    generator.writer.write.return_value = LlmResponse("m", json.dumps(payload["PREVIOUS_CANDIDATE"]))
    regenerated = await generator.generate(_context("generate", restored))
    assert regenerated.regeneration_count == 1 and not regenerated.review_feedback
    assert "REVIEW_FEEDBACK" in generator.writer.write.await_args.args[0][1].content
    assert "REVIEW_FEEDBACK" not in regenerated.review_source.payload
    with pytest.raises(PermanentFailure, match="返工后"):
        await generator.review(_context("review", regenerated))
    with pytest.raises(StoredPayloadError):
        await generator.segment(_context("segment", regenerated))


def test_review_cannot_change_target_or_claim_another_day():
    progress = _progress(D3)
    request = TopicInputProcessor.build_review_request(progress)
    operation = dict(_add_entry([1], "错误"), kind="update", target_entry_id=1)
    change = {"application_id": 1, "operation_id": 1, "operation": operation}
    with pytest.raises(TopicOutputError, match="同日旧条目"):
        TopicOutputParser.parse_review(_review("correct", change), request, progress)
    with pytest.raises(TopicOutputError, match="重复"):
        TopicOutputParser.parse_review(_review("correct", change, change), request, progress)


def test_invalid_cut_date_only_falls_back_for_natural_layout():
    window = TopicSegmentWindow(_history(2).entries, (), True)
    content = _layout({**_segment(), "cut_end_date": "invalid"})
    assert TopicOutputParser.parse_segments(content, window, None) == ()
    with pytest.raises(TopicOutputError):
        TopicOutputParser.parse_segments(content, window, [None])
    with pytest.raises(TopicOutputError, match="缺少 cut_end_date"):
        TopicOutputParser.parse_segments(_layout({}), window, None)


def test_segment_sources_use_window_numbers_and_report_all_errors():
    entries = _history(4).entries
    plan = replace(entries[2], kind=TopicEntryKind.PLAN, resolution=TopicPlanResolution.OPEN,
                   occurrence_time=None)
    window = TopicSegmentWindow((entries[0], entries[1], plan, entries[3]), (), True)
    first, second = entries[0].acquire_time, plan.acquire_time
    cuts = [first, second, None]
    valid = _layout(_segment(first, [1]), _segment(second, [2]), _segment())
    segments = TopicOutputParser.parse_segments(valid, window, cuts)
    assert segments[1].current_state == TopicCurrentState("确认", ("e1",))

    invalid = _layout(_segment(first, [1]), _segment(second, [1, 3, 2, 2]), _segment())
    with pytest.raises(TopicOutputError) as error:
        TopicOutputParser.parse_segments(invalid, window, cuts)
    assert "不在本段范围：[1]；属于 plan 非事件：[3]；重复引用：[2]" in str(error.value)


def test_segment_blocks_and_source_scope():
    doc = _history(15)
    window = TopicSegmentWindow(doc.entries, (), True)
    assert window.accepts([None])
    plan = replace(doc.entries[7], kind=TopicEntryKind.PLAN, resolution=TopicPlanResolution.OPEN,
                   occurrence_time=None, entry_id="plan")
    window = replace(window, entries=(*doc.entries[:8], plan, *doc.entries[8:]))
    assert window.block_count(window.entries) == 16 and not window.accepts([None])
    cuts = window.balanced_cuts()
    assert window.accepts(cuts)
    groups = window.partition(window.entries, cuts)
    assert any(plan in group and doc.entries[7] in group for group in groups)
    assert TopicOutputParser.parse_segments(_layout(_segment()), window, None) == ()
    for invalid in ([16], [9], [True], [1, 1]):
        with pytest.raises(TopicOutputError):
            TopicOutputParser.parse_segments(_layout(_segment(cuts[0], invalid), _segment()), window, cuts)
    with pytest.raises(TopicOutputError):
        TopicOutputParser.parse_segments(_layout(_segment(None, [1])), replace(window, entries=(plan,)), [None])
    sealed = TopicSegment(plan.acquire_time, "封存", "阶段")
    assert TopicOutputParser.parse_segments(
        _layout(_segment(plan.acquire_time)), TopicSegmentWindow((plan,), (sealed,), True), [plan.acquire_time],
    )[0].current_state is None


@pytest.mark.parametrize("sizes,expected", [
    ((16, 2, 3), [18, 3]),
    ((2, 3, 16), [2, 19]),
    ((2, 16, 3, 16, 2), [39]),
    ((2, 16, 16, 2), [36]),
    ((2, 16, 3, 4, 16, 2), [21, 22]),
    ((2, 15, 3), [2, 15, 3]),
])
def test_overflow_windows_cover_each_entry_once(sizes, expected):
    doc = _history(sum(sizes))
    segments = tuple(
        TopicSegment(doc.entries[sum(sizes[:i]) - 1].acquire_time, "阶段", "准备")
        for i in range(1, len(sizes))
    ) + (TopicSegment(None, "尾段", "活动"),)
    windows = TopicSegmentWindow.collect(doc, replace(doc, segments=segments))
    assert [len(window.entries) for window in windows] == expected
    assert tuple(entry for window in windows for entry in window.entries) == doc.entries
    assert tuple(segment for window in windows for segment in window.previous_segments) == segments


async def test_middle_overflow_moves_both_inner_cuts_and_keeps_outer_segments():
    doc = _history(26)
    days = [entry.acquire_time for entry in doc.entries]
    segments = tuple(TopicSegment(days[i], str(i), "准备") for i in (1, 4, 20, 23)) + (
        TopicSegment(None, "尾段", "活动"),
    )
    base = replace(doc, entries=doc.entries[:10] + doc.entries[11:], segments=segments)
    progress = _progress()
    published = replace(progress.review_source.base_topics[0], document=base)
    source = replace(progress.review_source, base_topics=(published,))
    app = replace(progress.applications[0], document=replace(doc, segments=segments))
    progress = replace(progress, review_source=source, applications=(app,), review_summary="通过")
    _, window, _ = TopicSegmentWindow.collect(app.document, base)
    payload = TopicInputProcessor.build_segment_payload(app, window, None)
    assert [item["cut_end_date"] for item in payload["PREVIOUS_SEGMENTS"]] == [
        days[i].isoformat() for i in (4, 20, 23)
    ]
    assert len(payload["DAY_BLOCKS"]) == 22
    assert not window.accepts([days[12], days[22]])
    generator = _generator()
    generator.writer.write.return_value = LlmResponse("m", _layout(
        _segment(days[12], [1]), _segment(days[23], [12]),
    ))
    result = await generator.segment(_context("segment", progress))
    layout = result.applications[0].document.segments
    assert [part.cut_end_date for part in layout] == [days[1], days[12], days[23], None]
    assert (layout[0], layout[-1]) == (segments[0], segments[-1])
    assert layout[2].current_state.source_entry_ids == ("e13",)
    generator.writer.write.assert_awaited_once()


async def test_local_split_fallback_replays_with_neighboring_tail():
    progress = _progress()
    doc = _history(17)
    end = doc.entries[15].acquire_time
    segments = (TopicSegment(end, "旧段", "准备", TopicCurrentState("旧", ("e0",))),
                TopicSegment(None, "尾段", "活动"))
    base = replace(doc, entries=doc.entries[1:], segments=segments)
    published = replace(progress.review_source.base_topics[0], document=base)
    source = replace(progress.review_source, base_topics=(published,))
    app = replace(progress.applications[0], document=replace(doc, segments=segments))
    progress = replace(progress, review_source=source, applications=(app,), review_summary="通过")
    generator = _generator()
    generator.writer.write.side_effect = [
        LlmResponse("m", _layout()),
        LlmResponse("m", _layout(_segment(doc.entries[7].acquire_time, [1]), _segment())),
    ]
    result = await generator.segment(_context("segment", progress))
    layout = result.applications[0].document.segments
    assert [part.cut_end_date for part in layout] == [doc.entries[7].acquire_time, None]
    assert layout[0].current_state.source_entry_ids == ("e0",)
    assert TopicJobProgress.from_json(json.loads(json.dumps(result.to_json()))) == result
    saved = None
    for call in generator.append_usage.await_args_list:
        saved = call.args[-1].merge_into(saved)
    replayed = await generator.segment(_context("segment", progress, LlmCallProgress.from_json(saved)))
    assert replayed == result and generator.writer.write.await_count == 2


async def test_empty_sealed_segment_hidden_and_tail_refreshed():
    progress = _progress()
    doc = _history(3)
    segments = (TopicSegment(D1, "旧段", "准备", TopicCurrentState("旧", ("e0",))),
                TopicSegment(None, "尾段", "活动"))
    published = replace(progress.review_source.base_topics[0], document=replace(doc, segments=segments))
    source = replace(progress.review_source, base_topics=(published,))
    changed = replace(doc, entries=(doc.entries[1], replace(doc.entries[2], statement="最新")), segments=segments)
    app = replace(progress.applications[0], document=changed)
    generator = _generator()
    generator.writer.write.return_value = LlmResponse("m", _layout(_segment()))
    result = await generator.segment(_context("segment", replace(
        progress, review_source=source, applications=(app,), review_summary="通过",
    )))
    layout = result.applications[0].document.segments
    assert layout[0].hidden and layout[0].cut_end_date == D1 and layout[0].current_state is None
    assert layout[1].segment_title == "共读"
    generator.writer.write.assert_awaited_once()


def test_review_expands_neighbors_and_redirects_current_state_to_old_id():
    request = _timeline_request(D1 + timedelta(days=4))
    doc = _history(20)
    published = replace(request.related_topics["book"], document=doc)
    day = doc.entries[2].acquire_time
    card = _card("a", "活动", "准备", day, "turn", "原话")
    record = StoredEventCardRecord("a", "c1", 1, card.content_hash(), CardState.STAGED, None, day, card)
    request = TopicInputProcessor.build_topic_request(TopicInput(
        "c1", "哥哥", (), (record,), (), {"a": ("book",)}, {"book": published},
    ))
    assert "e1" not in request.references.numbering.entry_ids
    app = _apply_operations(request, [_add_entry([1], "重复")],
                            {"text": "完成", "source_entries": [{"operation_id": 1}]})
    progress = TopicJobProgress(review_source=request.review_source(), applications=(app,))
    review = TopicInputProcessor.build_review_request(progress)
    assert {"e1", "e2", "e3"} <= set(review.references.numbering.entry_ids)
    assert len(review.payload["AFTER"][0]["entries"]) == 11
    operation = dict(_add_entry([1], "更正"), kind="update", target_entry_id=review.references.numbering.entry_number("e2"))
    output = _review("correct", {"application_id": 1, "operation_id": 1, "operation": operation})
    corrected = TopicOutputParser.parse_review(output, review, progress).applications[0].document
    assert corrected.current_state.source_entry_ids == ("e2",)
    assert corrected.entries[2].statement == "更正"
    assert corrected.entries[:2] == doc.entries[:2] and corrected.entries[3:] == doc.entries[3:]


async def test_real_stage_commits_preserve_rejection_and_layout_across_retry(tmp_path):
    async with open_sqlite(tmp_path / "topic-review.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        now = BackendTime.now()
        await _insert_delta(db, delta_id="d", character_id="c1", card_id="card-1", source_job_id="ej", created_at=now)
        key = await store.register_topic_job("c1")
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CONSOLIDATE_TOPIC}))
        progress = _progress(D3)
        await store.complete_memory_stage(key, job.attempt, progress)
        generator = _generator()
        generator.review_writer.write.side_effect = [
            LlmResponse("m", _review("regenerate")), LlmResponse("m", _review("pass")),
        ]
        rejected = await generator.review(_context("review", progress))
        await store.complete_memory_stage(key, job.attempt, rejected)
        await store.fail_memory_job(key, job.attempt, JobFailure.from_exception(TemporaryFailure("retry")))
        async with db.transaction() as session:
            (await session.get(MemoryJobRow, key)).available_at = now
        await _insert_delta(db, delta_id="extra", character_id="c1", card_id="b", source_job_id="ej2",
                            created_at=now + timedelta(seconds=1))
        resumed = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CONSOLIDATE_TOPIC}))
        assert resumed.stage == "generate" and resumed.topic_progress == rejected
        original = TopicInputProcessor.build_regeneration_request(rejected).payload["PREVIOUS_CANDIDATE"]
        generator.writer.write.side_effect = [LlmResponse("m", json.dumps(original)), LlmResponse("m", _layout(_segment()))]
        for stage in ("generate", "review", "segment"):
            result = await generator.execute_stage(MemoryJobExecutionContext(resumed))
            await store.complete_memory_stage(key, resumed.attempt, result)
            async with db.db_session() as session:
                row = await session.get(MemoryJobRow, key)
                persisted = resumed.kind.restore_progress(row.result_json)
                assert persisted == result
                resumed = replace(resumed, stage=row.stage, progress=persisted)
        assert resumed.stage == "index" and resumed.topic_progress.applications[0].document.segments
        async with db.db_session() as session:
            assert (await session.get(MemoryEventDeltaRow, "d")).settled_at is None
