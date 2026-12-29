"""验证画像审核操作、来源继承和审核结果的任务进度往返。"""

import json
from dataclasses import asdict, replace
from datetime import date, datetime, timezone

import pytest

from features.memory.domain.profile.extraction import UserProfileExtraction
from .profile_samples import profile_draft
from contracts.conversation import SealedWindowFacts
from contracts.memory import UserProfileCategory, UserProfileOperation, UserProfileStatus
from features.memory import SQLiteMemoryStore, migrate
from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.job import LLM_OUTPUT_ATTEMPTS_EXHAUSTED, MemoryTaskKind, StageCommitResult
from features.memory.domain.llm_progress import LlmCallProgress
from features.memory.domain.profile import (
    UserProfileChange, UserProfileDocument, UserProfileJobProgress, UserProfileOutputError,
    UserProfileReviewBase, UserProfileReviewResult, UserProfileReviewSource, UserProfileTurnEvidence,
)
from features.memory.production.user_profile.generator import UserProfileGenerator
from features.memory.production.user_profile.input_processor import UserProfileInputProcessor
from features.memory.production.user_profile.output_parser import UserProfileOutputParser
from features.memory.store.orm_models import MemoryDocumentVersionRow, MemoryJobRow, UserProfileFactRow
from features.memory.window_task_builder import UserProfileTaskBuilder
from features.memory.writer import MemoryWriter
from infrastructure.sqlite import open_sqlite
from shared.errors import TemporaryFailure
from shared.jobs import JobFailure
from shared.llm import LlmMessage, LlmResponse, LlmUsage


def _time(day):
    return datetime(2026, 4, day, tzinfo=timezone.utc)


def _source():
    return UserProfileReviewSource(
        source_window_ids=("w1", "w2"), character_id="char", user_appellation="主人", payload={},
        turn_evidences=(
            UserProfileTurnEvidence(1, "turn1", "w1", _time(3), ("我喝热茶。",)),
            UserProfileTurnEvidence(2, "turn2", "w2", _time(4), ("忘掉饮品偏好。",)),
        ),
    )


def _profile(fact_id, day):
    return UserProfileDocument(
        fact_id=fact_id, character_id="char", category=UserProfileCategory.INTERESTS_TASTES,
        name="饮品", statement="喜欢茶。", acquired_at=_time(day),
        evidence_turn_ids=(f"old-{day}",), evidence_quotes=("喜欢茶。",),
    )


def _change(operation, **kwargs):
    return UserProfileChange(
        operation=operation, change_reason="整理饮品偏好", category=UserProfileCategory.INTERESTS_TASTES,
        name="饮品", statement="喜欢热茶。", **kwargs,
    )


def test_review_add_round_trip_uses_actual_window_and_preserves_id():
    source = _source()
    change = _change(UserProfileOperation.ADD, source_turn_ids=("turn1",))
    result = UserProfileReviewResult.build(UserProfileReviewBase.from_revisions({}), {}, source, (change,))
    document, = result.documents
    assert document.source_window_id == "w1"
    assert document.acquired_at == _time(3)
    assert document.evidence_quotes == ("我喝热茶。",)
    progress = UserProfileJobProgress(
        review_source=source, drafts=(profile_draft(
            source, {"category": "interests_tastes", "name": "茶", "statement": "喜欢茶。"},
        ),), review_result=result,
    )
    assert UserProfileJobProgress.from_json(json.loads(json.dumps(progress.to_json()))) == progress


def test_review_revise_and_archive_use_new_evidence():
    active = {"a": _profile("a", 1)}
    revise = _change(UserProfileOperation.REVISE, target_id="a", source_turn_ids=("turn1",))
    revised, = revise.prepare_documents(_source(), active)
    assert revised.fact_id == "a" and revised.statement == "喜欢热茶。"
    assert revised.evidence_turn_ids == ("turn1",)
    forget = UserProfileChange(
        operation=UserProfileOperation.ARCHIVE, target_id="a", source_turn_ids=("turn2",),
        change_reason="用户要求忘记",
    )
    archived, = forget.prepare_documents(_source(), active)
    assert archived.status is UserProfileStatus.ARCHIVED
    assert archived.statement == active["a"].statement
    assert archived.acquired_at == _time(4)
    with pytest.raises(UserProfileOutputError):
        revise.prepare_documents(_source(), {"a": replace(active["a"], acquired_at=_time(5))})


def test_historical_merge_and_noop():
    active = {"a": _profile("a", 1), "b": _profile("b", 2)}
    base = UserProfileReviewBase.from_revisions({"b": 1, "a": 2})
    assert base == UserProfileReviewBase.from_revisions({"a": 2, "b": 1})
    assert UserProfileReviewResult.build(base, active, _source(), ()).documents == ()
    merge = _change(UserProfileOperation.MERGE, target_id="a", merge_ids=("b",), source_turn_ids=())
    result = UserProfileReviewResult.build(base, active, _source(), (merge,))
    primary, retired = result.documents
    assert primary.fact_id == "a" and primary.operation is UserProfileOperation.MERGE
    assert primary.evidence_turn_ids == ("old-1", "old-2")
    assert primary.evidence_quotes == ("喜欢茶。",)
    assert primary.acquired_at == _time(2) and primary.source_window_id is None
    assert retired.fact_id == "b" and retired.status is UserProfileStatus.ARCHIVED
    assert UserProfileReviewResult.from_json(result.to_json()) == result
    supplemented = replace(merge, source_turn_ids=("turn1",))
    updated, _ = supplemented.prepare_documents(_source(), active)
    assert updated.evidence_turn_ids == ("old-1", "old-2", "turn1")
    assert updated.acquired_at == _time(3)

    with pytest.raises(UserProfileOutputError):
        UserProfileReviewResult.build(base, active, _source(), (merge, supplemented))
    with pytest.raises(UserProfileOutputError):
        replace(merge, merge_ids=("a",))


def test_review_rejects_invalid_refs():
    revise = _change(UserProfileOperation.REVISE, target_id="a", source_turn_ids=("turn1",))
    with pytest.raises(UserProfileOutputError):
        replace(revise, source_turn_ids=())
    for invalid_target in ({}, {"a": replace(_profile("a", 1), character_id="another")}):
        with pytest.raises(UserProfileOutputError):
            revise.prepare_documents(_source(), invalid_target)
    with pytest.raises(UserProfileOutputError):
        replace(revise, source_turn_ids=("unknown",)).prepare_documents(_source(), {"a": _profile("a", 1)})


async def _seed_active_fact(
    db, *, fact_id: str, character_id: str, category: UserProfileCategory,
    day: int, revision: int = 1, status: UserProfileStatus = UserProfileStatus.ACTIVE,
) -> UserProfileDocument:
    doc = UserProfileDocument(
        fact_id=fact_id,
        character_id=character_id,
        category=category,
        name=f"画像-{fact_id}",
        statement=f"{fact_id} 的结论。",
        acquired_at=_time(day),
        usage_scenarios=(f"场景-{fact_id}",),
        evidence_quotes=(f"原话-{fact_id}",),
        status=status,
    )
    async with db.transaction() as session:
        session.add(UserProfileFactRow(
            fact_id=fact_id,
            character_id=character_id,
            category=category.value,
            name=doc.name,
            status=status.value,
            current_revision=revision,
            content_hash=doc.content_hash(),
            first_seen_at=doc.acquired_at,
            acquired_at=doc.acquired_at,
            created_at=doc.acquired_at,
            updated_at=doc.acquired_at,
        ))
        session.add(MemoryDocumentVersionRow(
            document_id=fact_id,
            revision=revision,
            kind="profile",
            parent_revision=revision - 1 if revision > 1 else None,
            content_hash=doc.content_hash(),
            document_json=doc.to_json(),
            format_version=1,
            created_at=doc.acquired_at,
        ))
    return doc


async def test_prepare_review_zero_profiles_and_candidate_numbering(tmp_path):
    async with open_sqlite(tmp_path / "review_zero.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)

        async def should_not_be_called(*_args, **_kwargs):
            raise AssertionError("审核准备与回放不得重新查询对话原文或角色资料")

        processor = UserProfileInputProcessor(
            store, should_not_be_called, should_not_be_called, should_not_be_called,
        )
        draft1 = profile_draft(_source(),
            {"category": "habits_routines", "name": "熬夜", "statement": "常熬夜。"},
        )
        draft2 = profile_draft(_source(),
            {"category": "interests_tastes", "name": "喝茶", "statement": "喜欢热茶。"},
        )

        request = await processor.prepare_review(_source(), (draft1, draft2))
        assert request.total_profiles == 0
        assert request.total_pages == 1
        assert request.base == UserProfileReviewBase.from_revisions({})
        assert request.candidate_refs == (1, 2)
        assert [item["candidate_ref"] for item in request.payload["CANDIDATES"]] == [1, 2]
        assert request.payload["EXISTING_PROFILES"] == {}
        assert "可以单独更正或忘记" in request.system_prompt
        assert "只改本次证据明确改变的部分" in request.system_prompt
        assert "逐条核对主画像和每条来源画像" in request.system_prompt
        assert "相处要求写进 statement" in request.system_prompt
        assert request.payload["EXISTING_PROFILES_PAGE"]["has_more"] is False
        assert request.payload["EXISTING_PROFILES_PAGE"]["total_count"] == 0


async def test_prepare_review_paging_character_isolation_and_replay_recovery(tmp_path):
    async with open_sqlite(tmp_path / "review_paging.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)

        # 写入本角色 17 条涉及栏目 active 画像 + 1 条不涉及栏目 + 1 条 archived + 1 条其他角色
        involved_cats = (
            UserProfileCategory.COMMUNICATION_STYLE,
            UserProfileCategory.HABITS_ROUTINES,
        )
        for index in range(1, 18):
            await _seed_active_fact(
                db,
                fact_id=f"pf-{index:02d}",
                character_id="char",
                category=involved_cats[index % len(involved_cats)],
                day=index,
                revision=1 if index % 2 else 2,
            )
        await _seed_active_fact(
            db, fact_id="pf-unrelated-cat", character_id="char",
            category=UserProfileCategory.LONG_TERM_ASPIRATIONS, day=19, status=UserProfileStatus.ACTIVE,
        )
        await _seed_active_fact(
            db, fact_id="pf-archived", character_id="char",
            category=UserProfileCategory.HABITS_ROUTINES, day=20, status=UserProfileStatus.ARCHIVED,
        )
        await _seed_active_fact(
            db, fact_id="pf-other-char", character_id="other-char",
            category=UserProfileCategory.HABITS_ROUTINES, day=21, status=UserProfileStatus.ACTIVE,
        )

        async def should_not_be_called(*_args, **_kwargs):
            raise AssertionError("审核准备与回放不得重新查询对话原文或角色资料")

        processor = UserProfileInputProcessor(
            store, should_not_be_called, should_not_be_called, should_not_be_called,
        )
        # 候选主栏目为 habits_routines，相邻候选栏目为 communication_style
        draft = profile_draft(_source(),
            {
                "category": "habits_routines",
                "related_categories": ["communication_style"],
                "name": "早起",
                "statement": "现在早起。",
            },
        )

        # 默认每页 15 条 → 17 条涉及栏目画像拆成 2 页（15 + 2），排除无关栏目/归档/他角色
        request = await processor.prepare_review(_source(), (draft,))
        assert request.total_profiles == 17
        assert request.total_pages == 2
        assert "pf-unrelated-cat" not in request.active_documents
        assert "pf-archived" not in request.active_documents
        assert "pf-other-char" not in request.active_documents

        page1_meta = request.payload["EXISTING_PROFILES_PAGE"]
        assert page1_meta["page"] == 1
        assert page1_meta["shown_count"] == 15
        assert page1_meta["remaining_count"] == 2
        assert page1_meta["has_more"] is True
        page1_items = [
            item
            for items in request.payload["EXISTING_PROFILES"].values()
            for item in items
        ]
        assert sorted(item["profile_ref"] for item in page1_items) == list(range(1, 16))
        # 审核输入包含原话证据，不包含内部 turn_id
        assert page1_items[0]["evidence_quotes"]
        assert "evidence_turn_ids" not in page1_items[0]

        # 翻到第 2 页（最后一页）：编号 16..17，告知全部展示完毕
        page2_message = processor.build_next_page_message(request, 2)
        assert "第 2/2 页" in page2_message
        assert "全部 17 条已展示完毕" in page2_message
        page2_payload = json.loads(page2_message.split("\n", 1)[1])
        page2_refs = [
            item["profile_ref"]
            for items in page2_payload["EXISTING_PROFILES"].values()
            for item in items
        ]
        assert sorted(page2_refs) == [16, 17]
        assert page2_payload["EXISTING_PROFILES_PAGE"]["has_more"] is False

        # 3 页场景（page_size=6）：第 2 页提示强制继续翻页
        three_page_request = await processor.prepare_review(_source(), (draft,), page_size=6)
        assert three_page_request.total_pages == 3
        mid_message = processor.build_next_page_message(three_page_request, 2)
        assert "第 2/3 页" in mid_message
        assert "后续还有 5 条未展示" in mid_message
        assert '{"status": "continue"}' in mid_message

        # 通过 LlmCallProgress 序列化并恢复，不重新查库也不重新读原文
        saved_call = LlmCallProgress.start(
            request.system_prompt, request.payload, request.to_call_source(),
        )
        restored_call = LlmCallProgress.from_json(json.loads(json.dumps(asdict(saved_call))))
        restored_request = processor.restore_review_request(_source(), restored_call)
        assert restored_request.base == request.base
        assert restored_request.numbering == request.numbering
        assert restored_request.candidate_refs == request.candidate_refs
        assert restored_request.active_documents == request.active_documents
        assert restored_request.page_slice(2) == request.page_slice(2)


async def test_parse_review_forced_paging_operations_and_candidate_coverage(tmp_path):
    async with open_sqlite(tmp_path / "review_parse.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        await _seed_active_fact(
            db, fact_id="pf-old-1", character_id="char",
            category=UserProfileCategory.INTERESTS_TASTES, day=1,
        )
        await _seed_active_fact(
            db, fact_id="pf-old-2", character_id="char",
            category=UserProfileCategory.INTERESTS_TASTES, day=2,
        )

        async def should_not_be_called(*_args, **_kwargs):
            raise AssertionError("不应重查原文")

        processor = UserProfileInputProcessor(
            store, should_not_be_called, should_not_be_called, should_not_be_called,
        )
        draft = profile_draft(_source(),
            {"category": "interests_tastes", "name": "喝热茶", "statement": "改喝热茶。"},
                {"category": "interests_tastes", "name": "闲聊噪声", "statement": "临时提了一句。"},
        )

        # 用 page_size=1 构造 2 页审核请求（pf-old-2 -> #1, pf-old-1 -> #2）
        request = await processor.prepare_review(_source(), (draft,), page_size=1)
        assert request.total_pages == 2
        assert request.candidate_refs == (1, 2)

        # 第 1 页（未看完）：仅允许 {"status": "continue"}，不允许提前提交 operations
        cont = UserProfileOutputParser.parse_review('{"status": "continue"}', request, current_page=1)
        assert cont.continue_paging is True
        assert cont.result is None

        early_submit = json.dumps({"selection_notes": [], "operations": []}, ensure_ascii=False)
        with pytest.raises(UserProfileOutputError):
            UserProfileOutputParser.parse_review(early_submit, request, current_page=1)

        # 第 2 页（最后一页）：漏审 candidate_ref=2 必须报错点名
        missing_candidate_json = json.dumps({
            "selection_notes": [],
            "operations": [{
                "op": "revise",
                "target_ref": 1,
                "merge_refs": [],
                "handled_candidate_refs": [1],
                "category": "interests_tastes",
                "name": "改喝热茶",
                "statement": "主人现在改喝热茶。",
                "rationale": None,
                "usage_scenarios": ["聊饮品时"],
                "change_reason": "更新饮品偏好",
                "source_turn_ids": [1],
            }],
        }, ensure_ascii=False)
        with pytest.raises(UserProfileOutputError) as exc_info:
            UserProfileOutputParser.parse_review(missing_candidate_json, request, current_page=2)
        assert "[2]" in " ".join(exc_info.value.errors)

        # 第 2 页（最后一页）：合法 revise + archive + 排除候选 #2 全部覆盖通过
        valid_review_json = json.dumps({
            "selection_notes": [{
                "item": "闲聊噪声",
                "decision": "exclude",
                "reason": "临时随口一提，非长期偏好",
                "candidate_refs": [2],
                "source_turn_ids": [1],
            }],
            "operations": [
                {
                    "op": "revise",
                    "target_ref": 1,
                    "merge_refs": [],
                    "handled_candidate_refs": [1],
                    "category": "interests_tastes",
                    "name": "改喝热茶",
                    "statement": "主人现在改喝热茶。",
                    "rationale": None,
                    "usage_scenarios": ["聊饮品时"],
                    "change_reason": "更新饮品偏好",
                    "source_turn_ids": [1],
                },
                {
                    "op": "archive",
                    "target_ref": 2,
                    "merge_refs": [],
                    "handled_candidate_refs": [],
                    "category": None,
                    "name": None,
                    "statement": None,
                    "rationale": None,
                    "usage_scenarios": [],
                    "change_reason": "用户明确要求忘掉旧饮品偏好",
                    "source_turn_ids": [2],
                },
            ],
        }, ensure_ascii=False)
        conflicting = json.loads(valid_review_json)
        conflicting["selection_notes"][0]["candidate_refs"] = [1, 2]
        with pytest.raises(UserProfileOutputError, match="同时采用和排除"):
            UserProfileOutputParser.parse_review(json.dumps(conflicting), request, current_page=2)

        outcome = UserProfileOutputParser.parse_review(valid_review_json, request, current_page=2)
        assert outcome.continue_paging is False
        assert outcome.result is not None
        assert len(outcome.result.documents) == 2
        revised_doc, archived_doc = outcome.result.documents
        assert revised_doc.fact_id == request.numbering.profile_id(1)
        assert revised_doc.statement == "主人现在改喝热茶。"
        assert revised_doc.evidence_quotes == ("我喝热茶。",)
        assert archived_doc.fact_id == request.numbering.profile_id(2)
        assert archived_doc.status is UserProfileStatus.ARCHIVED

        # 空操作（所有候选均在 selection_notes 排除）同样合法
        noop_json = json.dumps({
            "selection_notes": [{
                "item": "两条候选均无需变更",
                "decision": "exclude",
                "reason": "已有画像已准确覆盖",
                "candidate_refs": [1, 2],
                "source_turn_ids": [1],
            }],
            "operations": [],
        }, ensure_ascii=False)
        noop_outcome = UserProfileOutputParser.parse_review(noop_json, request, current_page=2)
        assert noop_outcome.result is not None
        assert noop_outcome.result.documents == ()

        # 纯历史 merge（source_turn_ids=[]）+ 排除候选
        merge_json = json.dumps({
            "selection_notes": [{
                "item": "新候选排除",
                "decision": "exclude",
                "reason": "顺手只做历史合并",
                "candidate_refs": [1, 2],
                "source_turn_ids": [],
            }],
            "operations": [{
                "op": "merge",
                "target_ref": 1,
                "merge_refs": [2],
                "handled_candidate_refs": [],
                "category": "interests_tastes",
                "name": "饮品合并",
                "statement": "合并后的饮品偏好。",
                "rationale": None,
                "usage_scenarios": ["聊饮品时"],
                "change_reason": "合并重复旧条目",
                "source_turn_ids": [],
            }],
        }, ensure_ascii=False)
        merge_outcome = UserProfileOutputParser.parse_review(merge_json, request, current_page=2)
        assert merge_outcome.result is not None
        assert len(merge_outcome.result.documents) == 2
        assert merge_outcome.result.documents[0].operation is UserProfileOperation.MERGE
        assert merge_outcome.result.documents[1].status is UserProfileStatus.ARCHIVED

        # 非法 profile_ref 被拒绝
        bad_ref_json = valid_review_json.replace('"target_ref": 1', '"target_ref": 99')
        with pytest.raises(UserProfileOutputError):
            UserProfileOutputParser.parse_review(bad_ref_json, request, current_page=2)


class _StubReviewWriter(MemoryWriter):
    """按预设序列返回审核响应或抛出网络故障的测试写入器。"""

    def __init__(self, responses: list[str | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[LlmMessage, ...]] = []

    async def write(self, messages: tuple[LlmMessage, ...]) -> LlmResponse:
        self.calls.append(messages)
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return LlmResponse(
            content=nxt,
            model="deepseek-flash",
            usage=LlmUsage(input_tokens=120, output_tokens=50, total_tokens=170),
        )


async def _register_job_at_review(
    db, store: SQLiteMemoryStore, *, window_id: str, draft: UserProfileExtraction,
):
    """登记并把画像任务推进到 review 阶段（已保存 generate 产物）。"""
    builder = UserProfileTaskBuilder()
    facts = SealedWindowFacts(
        window_id=window_id,
        conversation_id="conv-1",
        character_id="char",
        predecessor_window_id=None,
        sealed_at=_time(5),
        through_turn_seq=2,
        turn_total=2,
        complete_count=2,
        attribution_dates=(date(2026, 4, 5),),
    )
    await store.register_window_tasks(builder.registration_for(facts), builder.build_tasks(facts))
    kinds = frozenset({MemoryTaskKind.EXTRACT_PROFILE})
    candidate = (await store.scan_memory_jobs(kinds, limit=5))[0]
    claimed = await store.claim_memory_job(candidate.job_id, kinds)
    assert claimed is not None

    source = UserProfileReviewSource(
        source_window_ids=(window_id,),
        character_id="char",
        user_appellation="主人",
        payload={"WINDOW_TURNS": [{"turn": 1}, {"turn": 2}]},
        turn_evidences=(
            UserProfileTurnEvidence(1, "turn1", window_id, _time(3), ("我喝热茶。",)),
            UserProfileTurnEvidence(2, "turn2", window_id, _time(4), ("忘掉饮品偏好。",)),
        ),
    )
    gen_progress = UserProfileJobProgress(
        review_source=source,
        drafts=(draft,),
    )
    commit = await store.complete_memory_stage(claimed.job_id, claimed.attempt, gen_progress)
    assert commit is StageCommitResult.COMMITTED
    # 模拟重新领取进入 review（或沿用同一次领取的 review 状态）
    return claimed, source, gen_progress


async def test_review_generator_multi_page_correction_and_replay_recovery(tmp_path):
    async with open_sqlite(tmp_path / "review_gen.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        await _seed_active_fact(
            db, fact_id="pf-1", character_id="char",
            category=UserProfileCategory.INTERESTS_TASTES, day=1,
        )
        await _seed_active_fact(
            db, fact_id="pf-2", character_id="char",
            category=UserProfileCategory.INTERESTS_TASTES, day=2,
        )
        draft = profile_draft(_source(),
            {"category": "interests_tastes", "name": "热茶", "statement": "改喝热茶。"},
        )

        claimed, _, gen_progress = await _register_job_at_review(db, store, window_id="w1", draft=draft)

        async def should_not_be_called(*_args, **_kwargs):
            raise AssertionError("审核阶段不得重查原文")

        processor = UserProfileInputProcessor(
            store, should_not_be_called, should_not_be_called, should_not_be_called,
        )

        # 第 1 页：首轮误交卷被纠错 → 第 2 次回复 continue → 第 2 页网络超时走退避
        writer_attempt1 = _StubReviewWriter([
            '{"selection_notes": [], "operations": []}',
            '{"status": "continue"}',
            TemporaryFailure("network timeout"),
        ])
        gen1 = UserProfileGenerator(
            processor, UserProfileOutputParser(),
            writer=writer_attempt1, review_writer=writer_attempt1,
            append_usage=store.append_memory_usage, review_page_size=1,
        )
        review_job = replace(claimed, stage="review", progress=gen_progress)
        with pytest.raises(TemporaryFailure):
            await gen1.review(
                MemoryJobExecutionContext(job=review_job, save_feedback=store.save_llm_feedback)
            )
        assert len(writer_attempt1.calls) == 3

        # 任务失败退避后重新领取：第 1 页两轮历史从 llm_call_progress 重放，只补调第 2 页
        await store.fail_memory_job(
            claimed.job_id, claimed.attempt,
            JobFailure.from_execution_error(
                TemporaryFailure("network timeout"),
                kind=MemoryTaskKind.EXTRACT_PROFILE.value,
                stage="review",
                attempt=claimed.attempt,
            ),
        )
        # 模拟退避时间已到
        async with db.transaction() as session:
            row = await session.get(MemoryJobRow, claimed.job_id)
            assert row is not None
            row.available_at = _time(1)
        kinds = frozenset({MemoryTaskKind.EXTRACT_PROFILE})
        reclaimed = await store.claim_memory_job(claimed.job_id, kinds)
        assert reclaimed is not None
        assert reclaimed.stage == "review"
        assert reclaimed.llm_call_progress is not None

        final_json = json.dumps({
            "selection_notes": [],
            "operations": [{
                "op": "revise",
                "target_ref": 1,
                "merge_refs": [],
                "handled_candidate_refs": [1],
                "category": "interests_tastes",
                "name": "改喝热茶",
                "statement": "主人改喝热茶。",
                "rationale": None,
                "usage_scenarios": ["聊饮品时"],
                "change_reason": "更新饮品偏好",
                "source_turn_ids": [1],
            }],
        }, ensure_ascii=False)
        writer_attempt2 = _StubReviewWriter([final_json])
        gen2 = UserProfileGenerator(
            processor, UserProfileOutputParser(),
            writer=writer_attempt2, review_writer=writer_attempt2,
            append_usage=store.append_memory_usage, review_page_size=1,
        )
        reviewed_progress = await gen2.review(
            MemoryJobExecutionContext(job=reclaimed, save_feedback=store.save_llm_feedback)
        )
        # 重放期间没有重调第 1 页，只发起 1 次模型请求（第 2 页）
        assert len(writer_attempt2.calls) == 1
        assert reviewed_progress.review_result is not None
        assert len(reviewed_progress.review_result.documents) == 1

        commit = await store.complete_memory_stage(reclaimed.job_id, reclaimed.attempt, reviewed_progress)
        assert commit is StageCommitResult.COMMITTED
        async with db.db_session() as session:
            row = await session.get(MemoryJobRow, reclaimed.job_id)
            assert row is not None
            assert row.stage == "publish"
            assert row.state == "running"
            # 历史用量被完整保留（第 1 页 2 次 + 第 2 页 1 次 = 3 次成功响应）
            assert len((row.result_json or {}).get("usage", [])) == 3


async def test_review_generator_exhausted_and_base_change_only_resets_review(tmp_path):
    async with open_sqlite(tmp_path / "review_base_change.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        await _seed_active_fact(
            db, fact_id="pf-1", character_id="char",
            category=UserProfileCategory.INTERESTS_TASTES, day=1,
        )
        draft = profile_draft(_source(),
            {"category": "interests_tastes", "name": "热茶", "statement": "改喝热茶。"},
        )
        claimed, _, gen_progress = await _register_job_at_review(db, store, window_id="w1", draft=draft)

        async def should_not_be_called(*_args, **_kwargs):
            raise AssertionError("审核阶段不得重查原文")

        processor = UserProfileInputProcessor(
            store, should_not_be_called, should_not_be_called, should_not_be_called,
        )

        # 1. 连续 3 次非法输出 → 耗尽纠错机会
        bad_writer = _StubReviewWriter(["bad-1", "bad-2", "bad-3"])
        gen_bad = UserProfileGenerator(
            processor, UserProfileOutputParser(),
            writer=bad_writer, review_writer=bad_writer,
            append_usage=store.append_memory_usage,
        )
        review_job = replace(claimed, stage="review", progress=gen_progress)
        with pytest.raises(UserProfileOutputError) as exc_info:
            await gen_bad.review(
                MemoryJobExecutionContext(job=review_job, save_feedback=store.save_llm_feedback)
            )
        assert exc_info.value.error_type == LLM_OUTPUT_ATTEMPTS_EXHAUSTED
        assert len(bad_writer.calls) == 3

        # 2. 审核期间涉及栏目的已有画像新增了一条（底稿变化）→ 提交返回 SOURCE_CHANGED，
        #    仅退回 review 重审，保留提取候选与历史用量，不退回 generate
        good_json = json.dumps({
            "selection_notes": [{
                "item": "已有覆盖",
                "decision": "exclude",
                "reason": "无需变更",
                "candidate_refs": [1],
                "source_turn_ids": [1],
            }],
            "operations": [],
        }, ensure_ascii=False)
        good_writer = _StubReviewWriter([good_json])
        gen_good = UserProfileGenerator(
            processor, UserProfileOutputParser(),
            writer=good_writer, review_writer=good_writer,
            append_usage=store.append_memory_usage,
        )
        reviewed = await gen_good.review(
            MemoryJobExecutionContext(job=review_job, save_feedback=store.save_llm_feedback)
        )
        # 在 commit_stage 前模拟同一栏目新增一条有效画像
        await _seed_active_fact(
            db, fact_id="pf-new-concurrent", character_id="char",
            category=UserProfileCategory.INTERESTS_TASTES, day=3,
        )
        commit = await store.complete_memory_stage(claimed.job_id, claimed.attempt, reviewed)
        assert commit is StageCommitResult.SOURCE_CHANGED
        async with db.db_session() as session:
            row = await session.get(MemoryJobRow, claimed.job_id)
            assert row is not None
            assert row.stage == "review"
            assert row.state == "ready"
            restored = MemoryTaskKind.EXTRACT_PROFILE.restore_progress(row.result_json)
            assert restored.drafts == (draft,)
            assert restored.review_result is None
            assert len((row.result_json or {}).get("usage", [])) == 3
