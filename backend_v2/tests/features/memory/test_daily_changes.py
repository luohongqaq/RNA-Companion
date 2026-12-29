"""验证日记证据回填、旧底稿兼容和按快照修改。"""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta

import pytest

from contracts.conversation import InheritedSource
from features.memory import migrate
from features.memory.domain.daily.document import (
    DailyChange, DailyChangeOperation as Op, DailyDocument, DailyOutputError,
)
from features.memory.domain.daily.generation import DailyReviewInput
from features.memory.domain.daily.review import DailyIssueSeverity, DailyIssueType, DailyReviewDecision
from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.job import LLM_OUTPUT_ATTEMPTS_EXHAUSTED, MemoryTaskKind, StageCommitResult
from features.memory.production.daily.input_processor import DailyInputProcessor
from features.memory.memory_processing import MemoryJobExecutor
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.production.daily.output_parser import DailyOutputParser
from features.memory.store.orm_models import MemoryJobRow
from infrastructure.sqlite import open_sqlite
from shared.errors import StoredPayloadError, TemporaryFailure
from shared.jobs import Phase
from shared.llm import LlmResponse
from shared.time import BackendTime

from .test_daily_generation import output, request, turn
from .test_generators import multi_window_generator, register_daily_window, review_response


@pytest.mark.parametrize("wrong_window", [False, True])
async def test_publish_checks_windows_without_building_review_input(tmp_path, monkeypatch, wrong_window):
    """发布直接读候选，即使快照和候选同时指向错误窗口也不能发布。"""
    async with open_sqlite(tmp_path / "publish.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CREATE_DAILY}))
        progress = await multi_window_generator(store).generate(MemoryJobExecutionContext(job))
        assert progress.get_candidate() is progress.candidate
        if wrong_window:
            progress = replace(
                progress,
                candidate=replace(progress.candidate, source_window_ids=("other",)),
                review_source=replace(progress.review_source, source_window_ids=("other",)),
            )
        for stage in ("generate", "review"):
            assert await store.complete_memory_stage(key, job.attempt, progress) is StageCommitResult.COMMITTED, stage

        def unexpected_review_input(self):
            pytest.fail("发布不应构造审核输入")

        monkeypatch.setattr(type(progress), "build_review_input", unexpected_review_input)
        result = await store.complete_memory_stage(key, job.attempt, progress)
        published = await store.read_published_daily("c1", progress.memory_date)
        if wrong_window:
            assert result is StageCommitResult.SOURCE_CHANGED and published is None
        else:
            assert result is StageCommitResult.COMMITTED and published.document == progress.candidate


@pytest.mark.parametrize("repair", [True, False])
async def test_review_omitted_fact_is_corrected_or_removed_before_publication(tmp_path, repair):
    async with open_sqlite(tmp_path / "omission.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        kind = MemoryTaskKind.CREATE_DAILY
        job = await store.claim_memory_job(key, frozenset({kind}))
        generator = multi_window_generator(store)
        review = json.loads(review_response("revised", "修改后的标题").content)
        review["issues"].append(dict(review["issues"][0], entry_id="R1"))
        correction = {"changes": [{"operation": "replace", "entry_id": "R1",
                                  "entry": {"text": "我记住了。", "source_turn_ids": [1]}}]}
        generator.review_writer.write.side_effect = [
            LlmResponse("review", json.dumps(review)),
            LlmResponse("review", json.dumps(correction) if repair else "{}"),
            LlmResponse("review", "{}"),
        ]
        await MemoryJobExecutor(store, {kind: generator}).execute(job)
        calls = generator.review_writer.write.await_args_list
        assert len(calls) == (2 if repair else 3)
        feedback = json.loads(calls[1].args[0][-1].content.splitlines()[-1])
        assert [item["entry_id"] for item in feedback["INVALID_ENTRIES"]] == ["R1"]
        published = await store.read_published_daily("c1", job.daily_progress.memory_date)
        assert published.document.title == "修改后的标题"
        assert [entry.text for entry in published.document.reflections] == (["我记住了。"] if repair else [])


async def test_executor_revises_and_reviews_before_publication(tmp_path):
    """一次领取中只有指定条目被替换，复审通过后才发布合并结果。"""
    async with open_sqlite(tmp_path / "review.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        kind = MemoryTaskKind.CREATE_DAILY
        job = await store.claim_memory_job(key, frozenset({kind}))
        generator = multi_window_generator(store)
        feedback = json.loads(review_response("reject").content)
        feedback["issues"][0].update(entry_id="R1", source_turn_ids=[99])
        generator.review_writer.write.side_effect = [
            LlmResponse("review", json.dumps(feedback)), review_response(),
        ]
        generator.writer.write.side_effect = [
            LlmResponse("m", output()),
            LlmResponse("m", json.dumps({"changes": [
                {"operation": "delete", "entry_id": "M1"},
                {"operation": "replace", "entry_id": "R1",
                 "entry": {"text": "我想记住今天。", "source_turn_ids": [1]}},
            ]})),
        ]

        await MemoryJobExecutor(store, {kind: generator}).execute(job)
        first, second = generator.review_writer.write.await_args_list
        revision = json.loads(generator.writer.write.await_args_list[1].args[0][1].content)
        assert revision["PREVIOUS_DAILY"] == json.loads(first.args[0][1].content)["CANDIDATE"]
        assert revision["REVIEW_ISSUES"][0]["source_turn_ids"] == []
        assert revision["REVIEW_ISSUES"][0]["description"] == "需要处理"
        merged = json.loads(second.args[0][1].content)["CANDIDATE"]
        assert merged["memorable_moments"] == revision["PREVIOUS_DAILY"]["memorable_moments"]
        assert merged["reflections"][0]["text"] == "我想记住今天。"
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, key)
            assert row.state == Phase.DONE
            assert [(u["stage"], u["call_seq"]) for u in row.result_json["usage"]] == [
                ("generate", 1), ("review", 1), ("revise", 1), ("review", 2),
            ]
        published = await store.read_published_daily("c1", job.daily_progress.memory_date)
        assert published.document.reflections[0].text == "我想记住今天。"


async def test_reclaim_revision_with_saved_feedback(tmp_path):
    async with open_sqlite(tmp_path / "revision.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        kind = MemoryTaskKind.CREATE_DAILY
        kinds = frozenset({kind})
        job = await store.claim_memory_job(key, kinds)
        generator = multi_window_generator(store)
        feedback = json.loads(review_response("reject").content)
        feedback["issues"][0]["entry_id"] = "R1"
        generator.review_writer.write.return_value = LlmResponse("review", json.dumps(feedback))
        initial = await generator.execute_stage(MemoryJobExecutionContext(job))
        assert await store.complete_memory_stage(key, job.attempt, initial) is StageCommitResult.COMMITTED
        review_job = replace(job, stage="review", progress=initial)
        rejected = await generator.execute_stage(MemoryJobExecutionContext(review_job))
        assert await store.complete_memory_stage(key, job.attempt, rejected) is StageCommitResult.COMMITTED

        # 模拟审核提交后进程退出，下一代执行器只能从数据库恢复。
        async with database.transaction() as session:
            row = await session.get(MemoryJobRow, key)
            assert row.stage == "revise"
            row.lease_until = BackendTime.now() - timedelta(seconds=1)
        assert await store.reset_expired_memory_jobs() == 1
        resumed = await store.claim_memory_job(key, kinds)
        assert resumed.stage == "revise" and resumed.attempt > job.attempt
        assert resumed.daily_progress == rejected
        assert rejected.review_summary == "原文末尾截断" and rejected.revision_count == 0
        assert rejected.review_issues[0].severity is DailyIssueSeverity.CRITICAL
        assert rejected.review_issues[0].source_turn_ids == ("w12",)
        job_context = MemoryJobExecutionContext(resumed)
        # 只返回未授权的删除时不能误判为修改完成，也不能消耗业务修改次数。
        generator.writer.write.return_value = LlmResponse("m", json.dumps({
            "changes": [{"operation": "delete", "entry_id": "M1"}],
        }))
        with pytest.raises(DailyOutputError, match="纠错次数已用完"):
            await generator.execute_stage(job_context)
        assert "未提供可采用" in generator.writer.write.await_args.args[0][-1].content
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, key)
            assert row.stage == "revise" and kind.restore_progress(row.result_json) == rejected

        generator.writer.write.return_value = LlmResponse("m", json.dumps({
            "changes": [{"operation": "replace", "entry_id": "R1",
                         "entry": {"text": "我记得那天。", "source_turn_ids": [1]}}],
        }))
        revised = await generator.execute_stage(job_context)
        assert revised.candidate.reflections[0].text == "我记得那天。"
        assert revised.candidate.reflections[0].source_turn_ids == ("w12",)
        assert revised.candidate.memorable_moments == initial.candidate.memorable_moments
        assert revised.review_source == initial.review_source
        assert await store.complete_memory_stage(key, job.attempt, revised) is StageCommitResult.LEASE_LOST
        assert await store.complete_memory_stage(key, resumed.attempt, revised) is StageCommitResult.COMMITTED
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, key)
            assert row.stage == "review" and kind.restore_progress(row.result_json).revision_count == 1


@pytest.mark.parametrize("count", [True, -1, 0.5])
def test_invalid_revision_count_is_rejected(count):
    with pytest.raises(StoredPayloadError, match="修改次数"):
        MemoryTaskKind.CREATE_DAILY.restore_progress({"memory_date": "2026-01-03", "revision_count": count})


def generate_example():
    source = request(tuple(turn(f"t{i}") for i in range(1, 5)))
    example = source.system_prompt[source.system_prompt.index("{"):]
    assert "evidence_quotes" not in example
    return DailyOutputParser.parse_daily(example, source)


def test_generated_evidence_and_old_commitment_round_trip():
    document = generate_example()
    assert document.profile_facts[0].evidence_quotes == ("t2 的用户消息",)
    assert document.intentions[0].evidence_quotes == ("t3 的用户消息",)
    assert document.commitments[0].evidence_quotes == ("t4 的回复",)
    stored = document.to_json()
    assert DailyDocument.from_stored(stored) == document
    del stored["commitments"][0]["evidence_quotes"]
    assert DailyDocument.from_stored(stored).to_json() == stored


def test_review_receives_evidence_and_rebuilds_it_after_reference_change():
    source = request(tuple(turn(f"t{i}") for i in range(1, 5)))
    review = DailyInputProcessor.build_review_request(
        DailyReviewInput(source.payload, source.numbering, generate_example()),
    )
    body = deepcopy(review.payload["CANDIDATE"])
    assert body["profile_facts"][0]["evidence_quotes"] == ["t2 的用户消息"]
    entry = body["profile_facts"][0]
    assert entry.pop("entry_id") == "P1"
    entry.pop("evidence_quotes")
    entry["source_turn_ids"] = [1]
    raw = json.dumps({
        "review_result": "revised", "review_summary": "修改引用",
        "changes": [{"operation": "replace", "entry_id": "P1", "entry": entry}],
        "issues": [{"description": "来源错误", "entry_id": "P1", "type": "invalid_source",
                    "severity": "major", "source_turn_ids": [1]}],
    })
    daily_revision = DailyOutputParser.parse_daily_review(raw, review, local_changes=True).daily_revision
    assert daily_revision.entry_changes[0].entry.evidence_quotes == ("t1 的用户消息",)
    assert review.payload["CANDIDATE"]["profile_facts"][0]["source_turn_ids"] == [2]


@pytest.mark.parametrize("refs, expected", [([2], [2]), ([99], [])])
def test_revision_keeps_original_turns_and_numbered_candidate(refs, expected):
    source = request(tuple(turn(f"t{i}") for i in range(1, 5)))
    snapshot = DailyReviewInput(source.payload, source.numbering, generate_example())
    review = DailyInputProcessor.build_review_request(snapshot)
    raw = json.dumps({
        "review_result": "reject", "review_summary": "主线有误", "changes": [],
        "issues": [{"entry_id": "P1", "type": "incorrect_fact", "severity": "critical",
                    "description": "计划被写成结果", "source_turn_ids": refs}],
    })
    result = DailyOutputParser.parse_daily_review(raw, review, local_changes=True)
    assert result.issues[0].severity is DailyIssueSeverity.CRITICAL
    assert result.issues[0].type is DailyIssueType.INCORRECT_FACT
    revision = DailyInputProcessor.build_revision_request(
        snapshot, review_summary=result.summary, review_issues=result.issues,
    )
    assert revision.payload["WINDOW_TURNS"] == source.payload["WINDOW_TURNS"]
    assert revision.payload["PREVIOUS_DAILY"] == review.payload["CANDIDATE"]
    issue = revision.payload["REVIEW_ISSUES"][0]
    assert issue["description"] == "计划被写成结果"
    assert issue["source_turn_ids"] == expected
    assert [turn["turn"] for turn in issue["source_turns"]] == expected
    assert "PREVIOUS_DAILY" not in source.payload
    assert "entry_id" not in snapshot.candidate.to_json()["profile_facts"][0]
    assert len({source.system_prompt, review.system_prompt, revision.system_prompt}) == 3


def test_both_speakers_and_multiple_messages_in_context():
    first = turn("t1")
    extra = replace(first.user_messages[0], message_id="extra", message_seq=2, content="补充说明")
    first = replace(first, user_messages=(*first.user_messages, extra))
    source = request(
        turns=(turn("t2"),), earlier_date_turns=(first,),
        inherited=InheritedSource(predecessor_window_id="w0", through_seq=9, complete_turns=(turn("t0"),)),
    )
    raw = output(commitments=[dict(
        owner="both", status="open", text="说定了", target_date=None,
        source_turn_ids=[2, 3], evidence_quotes=["模型误写的证据"],
    )])
    document = DailyOutputParser.parse_daily(raw, source)
    assert document.commitments[0].evidence_quotes == (
        "t1 的用户消息", "补充说明", "t1 的回复", "t0 的用户消息", "t0 的回复",
    )


def test_continue_keeps_old_quotes_without_borrowing_them_for_another_fact():
    previous = generate_example()
    source = request(turns=(turn("t5"),), base_daily=previous)
    body = dict(source.payload["BASE_DAILY"])
    del body["memory_date"]
    for field in ("profile_facts", "intentions", "commitments"):
        body[field] = [{k: v for k, v in e.items() if k != "evidence_quotes"} for e in body[field]]
    assert DailyOutputParser.parse_daily(json.dumps(body), source).profile_facts == previous.profile_facts
    body["profile_facts"][0]["text"] = "另一个未经证实的偏好"
    with pytest.raises(DailyOutputError, match="缺少可核对的原文"):
        DailyOutputParser.parse_daily(json.dumps(body), source)


def test_changes_use_original_positions_and_leave_other_entries_untouched():
    doc = generate_example()
    first = doc.reflections[0]
    second = replace(first, text="第二条")
    third = replace(first, text="第三条")
    doc = replace(doc, reflections=(first, second, third))
    assert list(doc.assign_entry_ids()) == ["M1", "P1", "I1", "C1", "R1", "R2", "R3"]
    revised = replace(third, text="第三条修改")
    result = doc.apply_changes((
        DailyChange(Op.DELETE, "R1"), DailyChange(Op.REPLACE, "R3", revised),
        DailyChange(Op.ADD, "R", first),
    ), allowed_ids=frozenset({"R1", "R3", "R", "title"}), revised_title="新标题")
    assert result.title == "新标题"
    assert result.reflections == (second, revised, first)
    assert result.profile_facts[0] is doc.profile_facts[0]
    assert doc.reflections == (first, second, third)


def test_invalid_changes_do_not_block_valid_changes():
    doc = generate_example()
    original = doc.to_json()
    result = doc.apply_changes((
        DailyChange(Op.DELETE, "R1"),
        DailyChange(Op.DELETE, "P9"),
        DailyChange(Op.REPLACE, "P1", doc.reflections[0]),
        DailyChange(Op.DELETE, "P1", doc.profile_facts[0]),
        DailyChange(Op.DELETE, "I1"),
        DailyChange(Op.ADD, "P", doc.intentions[0]),
    ), allowed_ids=frozenset({"P1", "P9", "P", "I1"}), revised_title="越权")
    assert result == replace(doc, intentions=())
    assert doc.to_json() == original


def test_conflicting_operations_only_cancel_their_own_target():
    doc = generate_example()
    delete = DailyChange(Op.DELETE, "P1")
    changes = (delete, DailyChange(Op.REPLACE, "P1", doc.profile_facts[0]), delete)
    allowed = frozenset({"P1", "R1"})
    assert doc.apply_changes(changes, allowed_ids=allowed) is doc
    result = doc.apply_changes((*changes, DailyChange(Op.DELETE, "R1")), allowed_ids=allowed)
    assert result == replace(doc, reflections=())


@pytest.mark.parametrize("refs, expected", [
    ([1, 1, 2], ("t1", "t2")), ([1, 99], ()), ([True], ()), (None, ()), ("1", ()),
])
def test_review_keeps_feedback_when_issue_sources_are_unusable(refs, expected):
    raw = json.dumps({
        "review_result": "reject", "review_summary": "主线有误", "approved_daily": None,
        "issues": [{"field": "root", "type": "incorrect_fact", "severity": "critical",
                    "description": "计划被写成结果", "source_turn_ids": refs}],
    })
    review = DailyOutputParser.parse_daily_review(raw, request())
    assert review.rejection == "主线有误"
    assert review.issues[0].description == "计划被写成结果"
    assert review.issues[0].source_turn_ids == expected


@pytest.mark.parametrize("field", ["severity", "type"])
def test_unknown_issue_enum_is_a_daily_output_error(field):
    issue = {"entry_id": "P1", "severity": "major", "type": "incorrect_fact",
             "description": "计划被写成结果", "source_turn_ids": []}
    issue[field] = "unknown"
    raw = json.dumps({"review_result": "revised", "issues": [issue],
                      "changes": [{"operation": "delete", "entry_id": "P1"}], "review_summary": "修改"})
    with pytest.raises(DailyOutputError, match=rf"issues\[0\].*{field}.*unknown.*允许值"):
        DailyOutputParser.parse_daily_review(raw, request(), local_changes=True)


def test_daily_collects_errors_and_keeps_valid_entries_in_order():
    source = request()
    content = output(
        profile_facts=[
            {"kind": "background", "text": "第一条", "source_turn_ids": [1]},
            {"kind": "background", "text": "错误", "source_turn_ids": [1, 25, False]},
            {"kind": "unknown", "text": "分类错误", "source_turn_ids": [2]},
            {"kind": "preference", "text": "第二条", "source_turn_ids": [2]},
        ],
        intentions="错误类型", commitments=None,
        reflections=[{"unexpected": "多余", "source_turn_ids": [1]}],
    )
    result = DailyOutputParser.parse_daily_with_errors(content, source)
    assert [item.text for item in result.candidate.profile_facts] == ["第一条", "第二条"]
    assert result.candidate.profile_facts[1].evidence_quotes == ("t2 的用户消息",)
    assert len(result.errors) == 5
    # 相邻错误保留原始位置，后面的合法条目不会抢占待纠正的编号。
    assert [(item.field_name, item.index, item.entry_id) for item in result.invalid_entries] == [
        ("profile_facts", 1, "P2"), ("profile_facts", 2, "P3"), ("reflections", 0, "R1"),
    ]
    first, second, _ = result.invalid_entries
    assert len(first.errors) == 2
    assert first.raw == json.loads(content)["profile_facts"][1]
    assert second.raw == json.loads(content)["profile_facts"][2]
    assert "evidence_quotes" not in second.raw
    refs, second_ref, kind, section, fields = result.errors
    assert "profile_facts[1]" in refs and "source_turn_ids[1]" in refs and "25" in refs
    assert "source_turn_ids[2]" in second_ref and "1 至 2" in second_ref
    assert "profile_facts[2]" in kind and "preference" in kind
    assert "intentions" in section and "数组" in section
    assert "reflections[0]" in fields and "text" in fields and "unexpected" in fields
    with pytest.raises(DailyOutputError) as error:
        DailyOutputParser.parse_daily(content, source)
    assert all(message in str(error.value) for message in result.errors)


@pytest.mark.parametrize("first", [LlmResponse("m", "{", "length"), LlmResponse("m", None)])
async def test_daily_correction_retries_only_invalid_entries(tmp_path, first):
    async with open_sqlite(tmp_path / "correction.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CREATE_DAILY}))
        generator = multi_window_generator(store)
        invalid = output(reflections=[{"text": "错误", "source_turn_ids": [99, 100]}])
        correction = json.dumps({"changes": [{
            "operation": "replace", "entry_id": "R1",
            "entry": {"text": "我记下了这件事。", "source_turn_ids": [2]},
        }]}, ensure_ascii=False)
        generator.writer.write.side_effect = [first, LlmResponse("m", invalid), LlmResponse("m", correction)]
        progress = await generator.generate(MemoryJobExecutionContext(job))
        original, second, third = generator.writer.write.await_args_list
        assert second.args[0][:2] == original.args[0]
        if first.content and first.content.strip():
            assert second.args[0][2].content == first.content
        assert "PREVIOUS_ERRORS" in second.args[0][-1].content
        assert "纠正上次输出" in second.args[0][-1].content
        assert third.args[0][:-2] == second.args[0]
        feedback = third.args[0][-1].content
        item, = json.loads(feedback.splitlines()[-1])["INVALID_ENTRIES"]
        assert item["entry_id"] == "R1" and item["raw"]["text"] == "错误"
        assert "只纠正出错的条目" in feedback and "纠正上次输出" not in feedback
        assert progress.review_source.payload == json.loads(original.args[0][1].content)
        assert "PREVIOUS_ERRORS" not in progress.review_source.payload
        assert progress.candidate.reflections[0].text == "我记下了这件事。"


async def test_daily_network_failure_still_backs_off(tmp_path):
    async with open_sqlite(tmp_path / "network.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CREATE_DAILY}))
        generator = multi_window_generator(store)
        generator.writer.write.side_effect = [LlmResponse("m", "{"), TemporaryFailure("限流")]
        with pytest.raises(TemporaryFailure, match="限流"):
            await MemoryJobExecutor(store, {job.kind: generator}).execute(job)
        assert generator.writer.write.await_count == 2
        async with database.db_session() as session:
            row = await session.get(MemoryJobRow, key)
            assert row.state == Phase.READY and row.available_at > row.updated_at


def test_daily_unusable_body_has_no_candidate():
    source = request()
    invalid = DailyOutputParser.parse_daily_with_errors('{\n"title": }', source)
    assert invalid.candidate is None and "第2行第10列" in invalid.errors[0]
    assert invalid.invalid_entries == ()
    bad_title = DailyOutputParser.parse_daily_with_errors(output(title="", reflections=[None]), source)
    assert bad_title.candidate is None and len(bad_title.errors) == 2


def test_review_reports_each_invalid_issue_position():
    raw = json.loads(review_response("reject").content)
    raw["issues"] = [dict(raw["issues"][0], severity="unknown"), {}]
    with pytest.raises(DailyOutputError) as error:
        DailyOutputParser.parse_daily_review(json.dumps(raw), request(), local_changes=True)
    assert "issues[0]" in str(error.value) and "issues[1]" in str(error.value)


def test_entry_correction_only_requests_original_failed_positions():
    source = request()
    content = output(profile_facts=[
        {"kind": "background", "text": "第一条正确", "source_turn_ids": [1]},
        {"kind": "background", "text": "引用有误", "source_turn_ids": [25, 26]},
        {"kind": "unknown", "text": "分类有误", "source_turn_ids": [2]},
        {"kind": "preference", "text": "第四条正确", "source_turn_ids": [2]},
    ])
    result = DailyOutputParser.parse_daily_with_errors(content, source)
    correction = DailyInputProcessor.build_entry_correction_feedback(source, result.invalid_entries)
    assert "INVALID_ENTRIES" in correction and "阿凛" in correction
    assert "revised_title" not in correction
    payload = json.loads(correction.splitlines()[-1])
    items = payload["INVALID_ENTRIES"]
    assert payload == {"INVALID_ENTRIES": items}
    assert [(item["index"], item["entry_id"]) for item in items] == [(1, "P2"), (2, "P3")]
    assert [item["raw"] for item in items] == json.loads(content)["profile_facts"][1:3]
    assert len(items[0]["errors"]) == 2
    items[0]["raw"]["source_turn_ids"].clear()
    assert result.invalid_entries[0].raw["source_turn_ids"] == [25, 26]
    assert "INVALID_ENTRIES" not in source.payload


@pytest.mark.parametrize("direct_review", [True, False])
def test_failed_change_uses_target_and_only_its_feedback(direct_review):
    source = request(tuple(turn(f"t{i}") for i in range(1, 5)))
    snapshot = DailyReviewInput(source.payload, source.numbering, generate_example())
    original = DailyInputProcessor.build_review_request(snapshot)
    issue = dict(type="invalid_source", severity="major", description="核对来源", source_turn_ids=[2])
    raw = {
        "review_result": "revised", "review_summary": "检查两处引用",
        "issues": [dict(issue, entry_id="R1"), dict(issue, entry_id="P1")],
        "changes": [
            {"operation": "delete", "entry_id": "R1"},
            {"operation": "replace", "entry_id": "P1", "entry": {
                "kind": "background", "text": "我记得他提到过。", "source_turn_ids": [99],
            }},
        ],
    }
    review = DailyOutputParser.parse_daily_review(json.dumps(raw), original, local_changes=True)
    if not direct_review:
        original = DailyInputProcessor.build_revision_request(
            snapshot, review_summary=review.summary, review_issues=review.issues,
        )
    before = deepcopy(original.payload)
    retry = DailyInputProcessor.build_entry_correction_feedback(
        original, review.daily_revision.invalid_entries, review=review if direct_review else None,
    )
    assert original.payload == before
    payload = json.loads(retry.splitlines()[-1])
    item, = payload["INVALID_ENTRIES"]
    assert (item["index"], item["entry_id"], item["raw"]) == (1, "P1", raw["changes"][1])
    feedback, = payload["REVIEW_ISSUES"]
    assert feedback["entry_id"] == "P1" and feedback["source_turns"][0]["turn"] == 2
    assert {**original.payload, **payload}["REVIEW_SUMMARY"] == review.summary
    assert "WINDOW_TURNS" not in payload
    key = "CANDIDATE" if direct_review else "PREVIOUS_DAILY"
    assert key in original.payload and key not in payload
    raw["changes"][1]["entry"]["source_turn_ids"] = [2]
    corrected = DailyOutputParser.parse_daily_revision(json.dumps({"changes": raw["changes"][1:]}), original)
    assert corrected.entry_changes[0].entry.evidence_quotes == ("t2 的用户消息",)


def test_invalid_changes_keep_original_operations_without_guessing_targets():
    raw = [None, {"operation": "delete", "entry_id": 1}, {"operation": "replace", "entry_id": " "}]
    result = DailyOutputParser.parse_daily_revision(json.dumps({"changes": raw}), request())
    assert [item.raw for item in result.invalid_entries] == raw
    assert [item.index for item in result.invalid_entries] == [0, 1, 2]
    assert all(item.entry_id is None for item in result.invalid_entries)
    assert DailyInputProcessor.build_entry_correction_feedback(request(), result.invalid_entries) is None
    assert DailyInputProcessor.build_entry_correction_feedback(request(), ()) is None


def test_review_and_revision_keep_valid_changes_and_report_bad_entries():
    source = request()
    changes = [
        {"operation": "delete", "entry_id": "R1"},
        {"operation": "replace", "entry_id": "P1", "entry": {
            "text": "引用越界", "kind": "background", "source_turn_ids": [1, 99],
        }},
        {"operation": "add", "entry_id": "P", "entry": {
            "text": "当日观察", "kind": "background", "source_turn_ids": [2],
        }},
        {"operation": "replace", "entry_id": "M1", "entry": {}},
    ]
    raw = {"changes": changes, "revised_title": "新标题"}
    daily_revision = DailyOutputParser.parse_daily_revision(json.dumps(raw), source)
    assert [change.entry_id for change in daily_revision.entry_changes] == ["R1", "P"]
    assert daily_revision.entry_changes[1].entry.evidence_quotes == ("t2 的用户消息",)
    assert daily_revision.revised_title == "新标题"
    assert len(daily_revision.errors) == 2
    assert "changes[1]" in daily_revision.errors[0] and "99" in daily_revision.errors[0]
    assert "changes[3]" in daily_revision.errors[1]
    assert [(item.field_name, item.index, item.entry_id) for item in daily_revision.invalid_entries] == [
        ("changes", 1, "P1"), ("changes", 3, "M1"),
    ]
    assert [item.raw for item in daily_revision.invalid_entries] == [changes[1], changes[3]]
    assert "99" in daily_revision.invalid_entries[0].errors[0]
    assert "引用越界" not in repr(daily_revision.invalid_entries[0])
    raw.update(review_result="revised", review_summary="核对事实", issues=[{
        "entry_id": "P1", "type": "invalid_source", "severity": "major",
        "description": "来源有误", "source_turn_ids": [15, 16],
    }])
    review = DailyOutputParser.parse_daily_review(json.dumps(raw), source, local_changes=True)
    assert review.decision == DailyReviewDecision.REVISED
    assert review.issues[0].entry_id == "P1" and not review.issues[0].source_turn_ids
    assert review.daily_revision == daily_revision
    with pytest.raises(DailyOutputError):
        DailyOutputParser.parse_daily_review(json.dumps(raw), source)
    raw["review_result"] = "pass"
    with pytest.raises(DailyOutputError):
        DailyOutputParser.parse_daily_review(json.dumps(raw), source, local_changes=True)


@pytest.mark.parametrize("unresolved_issue", [
    None, "incorrect_fact", "wrong_attribution", "invalid_source", "unclear_wording",
])
async def test_review_direct_revision_retries_only_invalid_changes(tmp_path, unresolved_issue):
    """审核直接修改时保留已通过的修改项，只把失败项发回审核模型局部纠错。"""
    async with open_sqlite(tmp_path / "review_local.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CREATE_DAILY}))
        generator = multi_window_generator(store)
        source = request()
        candidate = DailyOutputParser.parse_daily(output(
            memorable_moments=[{"kind": "milestone", "text": "旧时刻", "source_turn_ids": [1]}],
            reflections=[{"text": "旧反思", "source_turn_ids": [1]}],
        ), source)
        review_source = source.review_source()
        progress = replace(job.daily_progress, candidate=candidate, review_source=review_source)
        job = replace(job, progress=progress)

        first = json.dumps({
            "review_result": "revised",
            "review_summary": "修正时刻和反思",
            "issues": [
                {"entry_id": "M1", "severity": "minor", "type": "unclear_wording",
                 "description": "调整时刻表述", "source_turn_ids": [1]},
                {"entry_id": "R1", "severity": "major", "type": "invalid_source",
                 "description": "修正反思来源", "source_turn_ids": [1]},
            ],
            "changes": [
                {"operation": "replace", "entry_id": "M1",
                 "entry": {"kind": "milestone", "text": "新时刻", "source_turn_ids": [1]}},
                {"operation": "replace", "entry_id": "R1",
                 "entry": {"text": "错来源反思", "source_turn_ids": [99]}},
            ],
        }, ensure_ascii=False)
        second = json.dumps({"changes": [
            {"operation": "replace", "entry_id": "R1",
             "entry": {"text": "新反思", "source_turn_ids": [2]}},
        ]}, ensure_ascii=False)
        if unresolved_issue:
            feedback = json.loads(first)
            feedback["issues"][1]["type"] = unresolved_issue
            # 两次局部纠错均失败，覆盖错误操作和无法解析的响应。
            invalid = json.dumps({"changes": feedback["changes"][1:]})
            last = second.replace('"replace"', '"add"') if unresolved_issue == "incorrect_fact" else "{"
            generator.review_writer.write.side_effect = [
                LlmResponse("review", json.dumps(feedback)), LlmResponse("review", invalid),
                LlmResponse("review", last),
            ]
        else:
            generator.review_writer.write.side_effect = [LlmResponse("review", first), LlmResponse("review", second)]

        updated = await generator.review_candidate(MemoryJobExecutionContext(job))
        assert generator.review_writer.write.await_count == (3 if unresolved_issue else 2)
        messages = generator.review_writer.write.await_args_list[1].args[0]
        retry_prompt = messages[-1].content
        retry_payload = json.loads(retry_prompt.splitlines()[-1])
        assert "只纠正出错的条目" in retry_prompt
        assert "CANDIDATE" in json.loads(messages[1].content)
        assert retry_payload["REVIEW_SUMMARY"] == "修正时刻和反思"
        assert [issue["entry_id"] for issue in retry_payload["REVIEW_ISSUES"]] == ["R1"]
        assert [item["entry_id"] for item in retry_payload["INVALID_ENTRIES"]] == ["R1"]
        assert updated.candidate.memorable_moments[0].text == "新时刻"
        if unresolved_issue is None:
            assert updated.candidate.reflections[0].text == "新反思"
        elif unresolved_issue == "unclear_wording":
            assert updated.candidate.reflections == candidate.reflections
        else:
            assert updated.candidate.reflections == ()
        assert candidate.reflections[0].text == "旧反思"


async def test_revise_retries_only_invalid_changes(tmp_path):
    """返工阶段保留已通过的修改项，只把失败项发回生成模型局部纠错。"""
    async with open_sqlite(tmp_path / "revise_local.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CREATE_DAILY}))
        generator = multi_window_generator(store)
        source = request()
        candidate = DailyOutputParser.parse_daily(output(
            memorable_moments=[{"kind": "milestone", "text": "旧时刻", "source_turn_ids": [1]}],
            reflections=[{"text": "旧反思", "source_turn_ids": [1]}],
        ), source)
        review_source = source.review_source()
        feedback = json.loads(review_response("reject").content)
        feedback["issues"] = [
            {"entry_id": "M1", "severity": "critical", "type": "incorrect_fact",
             "description": "修改时刻", "source_turn_ids": [1]},
            {"entry_id": "R1", "severity": "major", "type": "invalid_source",
             "description": "修改反思", "source_turn_ids": [1]},
        ]
        review = DailyOutputParser.parse_daily_review(json.dumps(feedback), source, local_changes=True)
        progress = replace(
            job.daily_progress, candidate=candidate, review_source=review_source,
            review_summary=review.summary, review_issues=review.issues,
        )
        job = replace(job, progress=progress)

        first = json.dumps({"changes": [
            {"operation": "replace", "entry_id": "M1",
             "entry": {"kind": "milestone", "text": "返工时刻", "source_turn_ids": [1]}},
            {"operation": "replace", "entry_id": "R1",
             "entry": {"text": "错来源", "source_turn_ids": [99]}},
        ]}, ensure_ascii=False)
        second = json.dumps({"changes": [
            {"operation": "replace", "entry_id": "R1",
             "entry": {"text": "返工反思", "source_turn_ids": [2]}},
        ]}, ensure_ascii=False)
        generator.writer.write.side_effect = [LlmResponse("m", first), LlmResponse("m", second)]

        updated = await generator.revise(MemoryJobExecutionContext(job))
        assert generator.writer.write.await_count == 2
        messages = generator.writer.write.await_args_list[1].args[0]
        retry_prompt = messages[-1].content
        retry_payload = json.loads(retry_prompt.splitlines()[-1])
        assert "只纠正出错的条目" in retry_prompt
        assert "PREVIOUS_DAILY" in json.loads(messages[1].content)
        assert [issue["entry_id"] for issue in retry_payload["REVIEW_ISSUES"]] == ["R1"]
        assert [item["entry_id"] for item in retry_payload["INVALID_ENTRIES"]] == ["R1"]
        assert updated.candidate.memorable_moments[0].text == "返工时刻"
        assert updated.candidate.reflections[0].text == "返工反思"
        assert updated.revision_count == 1 and updated.review_summary is None


async def test_revise_keeps_valid_changes_when_bad_entry_exhausts_attempts(tmp_path):
    """局部纠错用尽三次机会后，仍保留并应用首次生成中合法的修改项。"""
    async with open_sqlite(tmp_path / "revise_partial.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CREATE_DAILY}))
        generator = multi_window_generator(store)
        source = request()
        candidate = DailyOutputParser.parse_daily(output(
            memorable_moments=[{"kind": "milestone", "text": "旧时刻", "source_turn_ids": [1]}],
            reflections=[{"text": "旧反思", "source_turn_ids": [1]}],
        ), source)
        review_source = source.review_source()
        feedback = json.loads(review_response("reject").content)
        feedback["issues"] = [
            {"entry_id": "M1", "severity": "critical", "type": "incorrect_fact",
             "description": "修改时刻", "source_turn_ids": [1]},
            {"entry_id": "R1", "severity": "major", "type": "invalid_source",
             "description": "修改反思", "source_turn_ids": [1]},
        ]
        review = DailyOutputParser.parse_daily_review(json.dumps(feedback), source, local_changes=True)
        progress = replace(
            job.daily_progress, candidate=candidate, review_source=review_source,
            review_summary=review.summary, review_issues=review.issues,
        )
        job = replace(job, progress=progress)

        first = json.dumps({"changes": [
            {"operation": "replace", "entry_id": "M1",
             "entry": {"kind": "milestone", "text": "返工时刻", "source_turn_ids": [1]}},
            {"operation": "replace", "entry_id": "R1",
             "entry": {"text": "错来源", "source_turn_ids": [99]}},
        ]}, ensure_ascii=False)
        still_bad = json.dumps({"changes": [
            {"operation": "replace", "entry_id": "R1",
             "entry": {"text": "还是错", "source_turn_ids": [88]}},
        ]}, ensure_ascii=False)
        generator.writer.write.side_effect = [
            LlmResponse("m", first), LlmResponse("m", still_bad), LlmResponse("m", still_bad),
        ]

        updated = await generator.revise(MemoryJobExecutionContext(job))
        assert generator.writer.write.await_count == 3
        assert updated.candidate.memorable_moments[0].text == "返工时刻"
        assert updated.candidate.reflections == ()


@pytest.mark.parametrize("issue_type", ["invalid_source", "unclear_wording"])
async def test_revise_exhausts_when_all_changes_fail(tmp_path, issue_type):
    """仅事实类问题允许以删除完成返工，措辞问题沿用原有的耗尽处理。"""
    async with open_sqlite(tmp_path / "revise_exhaust.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        key = await register_daily_window(store, "w1", 1)
        job = await store.claim_memory_job(key, frozenset({MemoryTaskKind.CREATE_DAILY}))
        generator = multi_window_generator(store)
        source = request()
        candidate = DailyOutputParser.parse_daily(output(
            reflections=[{"text": "旧反思", "source_turn_ids": [1]}],
        ), source)
        review_source = source.review_source()
        feedback = json.loads(review_response("reject").content)
        feedback["issues"] = [{
            "entry_id": "R1", "severity": "critical", "type": issue_type,
            "description": "修改反思", "source_turn_ids": [1],
        }]
        review = DailyOutputParser.parse_daily_review(json.dumps(feedback), source, local_changes=True)
        progress = replace(
            job.daily_progress, candidate=candidate, review_source=review_source,
            review_summary=review.summary, review_issues=review.issues,
        )
        job = replace(job, progress=progress)

        bad = json.dumps({"changes": [
            {"operation": "replace", "entry_id": "R1",
             "entry": {"text": "错来源", "source_turn_ids": [99]}},
        ]}, ensure_ascii=False)
        generator.writer.write.side_effect = [LlmResponse("m", bad)] * 3

        if issue_type == "invalid_source":
            updated = await generator.revise(MemoryJobExecutionContext(job))
            assert updated.candidate.reflections == ()
            assert updated.candidate.memorable_moments == candidate.memorable_moments
            assert updated.revision_count == 1 and updated.review_summary is None
        else:
            with pytest.raises(DailyOutputError) as exc:
                await generator.revise(MemoryJobExecutionContext(job))
            assert exc.value.error_type == LLM_OUTPUT_ATTEMPTS_EXHAUSTED
        assert generator.writer.write.await_count == 3
