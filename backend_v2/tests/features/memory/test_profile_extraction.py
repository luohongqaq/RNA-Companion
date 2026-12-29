"""验证 10.2 用户画像登记链、V21 迁移、输入处理、解析回填与多路采样短路。"""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from contracts.character import CharacterProfile
from .profile_samples import profile_draft
from contracts.conversation import (
    SealedWindowFacts,
    SourceMessage,
    TurnSource,
    WindowSource,
)
from contracts.memory import UserProfileCategory
from features.memory import MEMORY_SCHEMA, SQLiteMemoryStore, migrate
from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.job import MemoryTaskKind, StageCommitResult
from features.memory.domain.llm_progress import LlmCallProgress, LlmSample, LlmTurn
from features.memory.domain.profile.progress import UserProfileJobProgress
from shared.errors import PermanentFailure, TemporaryFailure
from shared.jobs import JobFailure
from shared.time import BackendTime
from features.memory.domain.profile.extraction import (
    UserProfileExplicitAction,
    UserProfileOutputError,
)
from shared.llm import LlmMessage, LlmResponse, LlmUsage
from features.memory.domain.registration import MemoryChain, RegistrationStatus
from features.memory.production.user_profile.generator import UserProfileGenerator
from features.memory.production.user_profile.input_processor import UserProfileInputProcessor
from features.memory.production.user_profile.output_parser import UserProfileOutputParser
from features.memory.store.orm_models import MemoryJobRow
from features.memory.window_task_builder import UserProfileTaskBuilder
from features.memory.writer import MemoryWriter
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite


def _ts(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 4, 12, hour, minute, tzinfo=timezone.utc)


def _schema_up_to(version: int) -> ModuleSchema:
    return ModuleSchema(name=MEMORY_SCHEMA.name, versions=MEMORY_SCHEMA.versions[:version])


def _make_character_profile() -> CharacterProfile:
    return CharacterProfile(
        name="小猫娘",
        user_appellation="主人",
        card=(
            "## 身份背景\n我是陪伴主人的猫娘。\n\n"
            "## 语言指纹\n句尾经常带喵。"
        ),
        system_prompt="回复必须使用特殊演出格式",
    )


def _make_msg(
    message_id: str,
    turn_id: str,
    message_seq: int,
    role: str,
    content: str,
    created_at: datetime,
) -> SourceMessage:
    return SourceMessage(
        message_id=message_id,
        turn_id=turn_id,
        message_seq=message_seq,
        role=role,
        content=content,
        created_at=created_at,
        visual=None,
        local_date=date(2026, 4, 12),
    )


def _make_window_source(window_id: str = "win-1") -> WindowSource:
    turn1 = TurnSource(
        window_id=window_id,
        turn_id="turn-1",
        turn_seq=1,
        input_version=1,
        user_messages=(
            _make_msg(
                "m1", "turn-1", 1, "user",
                "以后记住，讨论技术问题时先直接给我结论，别绕弯子。",
                _ts(10, 0),
            ),
            _make_msg(
                "m2", "turn-1", 2, "user",
                "我白天开会多，喜欢直接看重点。",
                _ts(10, 5),
            ),
        ),
        accepted_reply=_make_msg(
            "m3", "turn-1", 3, "assistant",
            "好哒主人，以后技术问题我都先给结论喵！",
            _ts(10, 6),
        ),
    )
    turn2 = TurnSource(
        window_id=window_id,
        turn_id="turn-2",
        turn_seq=2,
        input_version=1,
        user_messages=(
            _make_msg(
                "m4", "turn-2", 1, "user",
                "另外忘掉我以前说喜欢喝美式，最近胃不舒服改喝热茶了。",
                _ts(11, 30),
            ),
        ),
        accepted_reply=_make_msg(
            "m5", "turn-2", 2, "assistant",
            "收到，以后只记得主人现在喝热茶啦。",
            _ts(11, 31),
        ),
    )
    return WindowSource(
        conversation_id="conv-1",
        turns=(turn1, turn2),
        inherited=None,
    )


class _StubProfileWriter(MemoryWriter):
    """按调用顺序返回预设响应的测试用写入器。"""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[LlmMessage, ...]] = []

    async def write(self, messages: tuple[LlmMessage, ...]) -> LlmResponse:
        self.calls.append(messages)
        text = self._responses.pop(0)
        return LlmResponse(
            content=text,
            model="glm-5.3-flash",
            usage=LlmUsage(input_tokens=100, output_tokens=40, total_tokens=140),
        )


async def test_v20_to_v21_registration_and_ready_queue_order(tmp_path):
    async with open_sqlite(tmp_path / "profile_reg.db") as db:
        await SchemaMigrator(db).apply((_schema_up_to(20),))
        await migrate(db)
        store = SQLiteMemoryStore(db)
        builder = UserProfileTaskBuilder()

        facts1 = SealedWindowFacts(
            window_id="win-1",
            conversation_id="conv-1",
            character_id="char-1",
            predecessor_window_id=None,
            sealed_at=_ts(9),
            through_turn_seq=2,
            turn_total=2,
            complete_count=2,
            attribution_dates=(date(2026, 4, 12),),
        )
        facts2 = SealedWindowFacts(
            window_id="win-2",
            conversation_id="conv-1",
            character_id="char-1",
            predecessor_window_id="win-1",
            sealed_at=_ts(10),
            through_turn_seq=2,
            turn_total=2,
            complete_count=2,
            attribution_dates=(date(2026, 4, 12),),
        )

        # 两窗连续登记均应成功排队，不返回 BUSY
        status1 = await store.register_window_tasks(builder.registration_for(facts1), builder.build_tasks(facts1))
        status2 = await store.register_window_tasks(builder.registration_for(facts2), builder.build_tasks(facts2))
        dup = await store.register_window_tasks(builder.registration_for(facts1), builder.build_tasks(facts1))
        assert status1 is RegistrationStatus.CREATED
        assert status2 is RegistrationStatus.CREATED
        assert dup is RegistrationStatus.EXISTS

        # 两个任务都已到期时按封存时间选择队首。
        kinds = frozenset({MemoryTaskKind.EXTRACT_PROFILE})
        candidates = await store.scan_memory_jobs(kinds, limit=10)
        assert len(candidates) == 1
        claimed = await store.claim_memory_job(candidates[0].job_id, kinds)
        assert claimed is not None
        assert claimed.window_id == "win-1"
        assert claimed.stage == "generate"


async def test_profile_input_processor_and_parser_auto_fill_evidence_and_acquired_at(tmp_path):
    async with open_sqlite(tmp_path / "profile_parse.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        window_source = _make_window_source("win-1")
        char_profile = _make_character_profile()

        async def read_predecessor(window_id, snapshot_id):
            return None

        async def read_window(window_id, character_id):
            return window_source

        async def read_profile(character_id):
            return char_profile

        processor = UserProfileInputProcessor(store, read_predecessor, read_window, read_profile)

        builder = UserProfileTaskBuilder()
        facts = SealedWindowFacts(
            window_id="win-1", conversation_id="conv-1", character_id="char-1",
            predecessor_window_id=None, sealed_at=_ts(12), through_turn_seq=2,
            turn_total=2, complete_count=2,
            attribution_dates=(date(2026, 4, 12),),
        )
        await store.register_window_tasks(builder.registration_for(facts), builder.build_tasks(facts))
        kinds = frozenset({MemoryTaskKind.EXTRACT_PROFILE})
        candidate = (await store.scan_memory_jobs(kinds, limit=5))[0]
        claimed = await store.claim_memory_job(candidate.job_id, kinds)
        assert claimed is not None

        profile_input = await processor.prepare_user_profile(claimed)
        request = processor.build_extraction_request(profile_input)

        # 验证传入精简角色背景（不含回复用 system_prompt 和语言风格口癖）
        character_context = request.payload["CHARACTER_CONTEXT"]
        assert "system_prompt" not in character_context
        assert "身份背景" in character_context["card"]
        assert "语言指纹" not in character_context["card"]
        assert "主人" in request.system_prompt
        assert "可以单独更正或忘记" in request.system_prompt
        assert "不要把特定处境下的压力或情绪泛化为性格" in request.system_prompt

        # 解析模型输出：模型只选 source_turn_ids，后端自动填原话与最晚时间
        raw_output = json.dumps({
            "selection_notes": [
                {
                    "item": "技术沟通先给结论",
                    "decision": "keep",
                    "reason": "主人明确要求以后都这样做。",
                    "source_turn_ids": [1],
                }
            ],
            "candidates": [
                {
                    "category": "communication_style",
                    "name": "技术讨论偏好先给结论",
                    "statement": "主人希望讨论技术问题时直接先给结论，不要绕弯子。",
                    "rationale": "白天开会多，喜欢直接看重点。",
                    "usage_scenarios": ["回答技术问题或给方案建议时"],
                    "explicit_action": "remember",
                    "source_turn_ids": [1],
                },
                {
                    "category": "interests_tastes",
                    "name": "改喝热茶不再喝美式",
                    "statement": "主人因为胃不舒服改喝热茶，要求忘掉以前喜欢喝美式的记录。",
                    "rationale": "最近胃不舒服。",
                    "usage_scenarios": ["聊饮品偏好或关心身体时"],
                    "explicit_action": "forget",
                    "source_turn_ids": [1, 2],
                },
            ],
        }, ensure_ascii=False)

        parsed = UserProfileOutputParser.parse_extraction(raw_output, request)
        assert len(parsed.candidates) == 2

        first = parsed.candidates[0]
        assert first.category is UserProfileCategory.COMMUNICATION_STYLE
        assert first.explicit_action is UserProfileExplicitAction.REMEMBER
        assert first.source_turn_ids == ("turn-1",)
        # 同一回合两条用户消息都自动回填，且取该回合最晚消息时间 10:05
        assert first.evidence_quotes == (
            "以后记住，讨论技术问题时先直接给我结论，别绕弯子。",
            "我白天开会多，喜欢直接看重点。",
        )
        assert first.acquired_at == _ts(10, 5)

        second = parsed.candidates[1]
        assert second.explicit_action is UserProfileExplicitAction.FORGET
        assert second.source_turn_ids == ("turn-1", "turn-2")
        # 引用 turn 1 + turn 2，最晚时间为 turn-2 的 11:30
        assert second.acquired_at == _ts(11, 30)

        # 非法回合编号被拒绝
        bad_output = json.dumps({
            "selection_notes": [],
            "candidates": [{
                "category": "communication_style",
                "name": "非法引用",
                "statement": "引用了不存在的回合。",
                "rationale": None,
                "usage_scenarios": ["聊天时"],
                "explicit_action": None,
                "source_turn_ids": [99],
            }],
        }, ensure_ascii=False)
        with pytest.raises(UserProfileOutputError):
            UserProfileOutputParser.parse_extraction(bad_output, request)


async def test_profile_generator_multi_sample_correction_and_empty_short_circuit(tmp_path):
    async with open_sqlite(tmp_path / "profile_gen.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        window_source = _make_window_source("win-1")
        char_profile = _make_character_profile()

        async def read_predecessor(window_id, snapshot_id):
            return None

        async def read_window(window_id, character_id):
            return window_source

        async def read_profile(character_id):
            return char_profile

        processor = UserProfileInputProcessor(store, read_predecessor, read_window, read_profile)
        builder = UserProfileTaskBuilder()
        kinds = frozenset({MemoryTaskKind.EXTRACT_PROFILE})

        # 场景 1：全部采样均无候选 → generate 完成后直接短路到 DONE，跳过 review 和 publish
        facts_empty = SealedWindowFacts(
            window_id="win-empty", conversation_id="conv-1", character_id="char-1",
            predecessor_window_id=None, sealed_at=_ts(9), through_turn_seq=2,
            turn_total=2, complete_count=2,
            attribution_dates=(date(2026, 4, 12),),
        )
        await store.register_window_tasks(builder.registration_for(facts_empty), builder.build_tasks(facts_empty))
        cand_empty = (await store.scan_memory_jobs(kinds, limit=5))[0]
        claimed_empty = await store.claim_memory_job(cand_empty.job_id, kinds)
        assert claimed_empty is not None

        empty_json = json.dumps({"selection_notes": [], "candidates": []}, ensure_ascii=False)
        writer_empty = _StubProfileWriter([empty_json, empty_json])
        processor_empty = UserProfileInputProcessor(
            store, read_predecessor,
            lambda wid, cid: _async_return(_make_window_source(wid)),
            read_profile,
        )
        gen_empty = UserProfileGenerator(
            processor_empty, UserProfileOutputParser(),
            writer=writer_empty, append_usage=store.append_memory_usage, generation_count=2,
        )
        progress_empty = await gen_empty.generate(
            MemoryJobExecutionContext(job=claimed_empty, save_feedback=store.save_llm_feedback)
        )
        assert progress_empty.has_candidates is False
        assert len(progress_empty.drafts) == 2

        commit_empty = await store.complete_memory_stage(claimed_empty.job_id, claimed_empty.attempt, progress_empty)
        assert commit_empty is StageCommitResult.COMMITTED
        async with db.db_session() as session:
            row = await session.get(MemoryJobRow, claimed_empty.job_id)
            assert row is not None
            assert row.state == "done"
            assert row.completed_by == claimed_empty.job_id
            assert row.stage == "generate"

        # 场景 2：有候选 + 其中一路首轮格式错误触发纠错成功 → 推进到 review 阶段
        facts_hit = SealedWindowFacts(
            window_id="win-1", conversation_id="conv-1", character_id="char-1",
            predecessor_window_id="win-empty", sealed_at=_ts(12), through_turn_seq=2,
            turn_total=2, complete_count=2,
            attribution_dates=(date(2026, 4, 12),),
        )
        await store.register_window_tasks(builder.registration_for(facts_hit), builder.build_tasks(facts_hit))
        cand_hit = (await store.scan_memory_jobs(kinds, limit=5))[0]
        claimed_hit = await store.claim_memory_job(cand_hit.job_id, kinds)
        assert claimed_hit is not None

        valid_hit_json = json.dumps({
            "selection_notes": [],
            "candidates": [{
                "category": "communication_style",
                "name": "偏好先给结论",
                "statement": "主人希望讨论技术问题时先给结论。",
                "rationale": None,
                "usage_scenarios": ["回答技术问题时"],
                "explicit_action": "remember",
                "source_turn_ids": [1],
            }],
        }, ensure_ascii=False)
        writer_hit = _StubProfileWriter(["not-json", f"```json\n{valid_hit_json}\n```", empty_json])
        gen_hit = UserProfileGenerator(
            processor, UserProfileOutputParser(),
            writer=writer_hit, append_usage=store.append_memory_usage, generation_count=2,
        )
        progress_hit = await gen_hit.generate(
            MemoryJobExecutionContext(job=claimed_hit, save_feedback=store.save_llm_feedback)
        )
        assert progress_hit.has_candidates is True
        assert len(progress_hit.drafts) == 2
        saved = json.loads(json.dumps(progress_hit.to_json()))
        assert "has_candidates" not in saved
        restored = UserProfileJobProgress.from_json(saved)
        assert restored == progress_hit
        review = await processor.prepare_review(restored.review_source, restored.drafts)
        assert review.payload["CANDIDATES"][0]["source_turn_ids"] == [1]

        commit_hit = await store.complete_memory_stage(claimed_hit.job_id, claimed_hit.attempt, progress_hit)
        assert commit_hit is StageCommitResult.COMMITTED
        async with db.db_session() as session:
            row = await session.get(MemoryJobRow, claimed_hit.job_id)
            assert row is not None
            assert row.state == "running"
            assert row.stage == "review"
            assert row.completed_by is None


async def _claim_profile_batch(store):
    """让首窗失败，后窗接管跨日原文。"""
    builder = UserProfileTaskBuilder()
    kinds = frozenset({MemoryTaskKind.EXTRACT_PROFILE})
    for offset in range(2):
        day = _ts(12) + timedelta(days=offset)
        facts = SealedWindowFacts(
            window_id=f"win-{offset + 1}", conversation_id="conv-1", character_id="char-1",
            predecessor_window_id="win-1" if offset else None, sealed_at=day,
            through_turn_seq=2, turn_total=2, complete_count=2, attribution_dates=(day.date(),),
        )
        await store.register_window_tasks(builder.registration_for(facts), builder.build_tasks(facts))
    first, = await store.scan_memory_jobs(kinds, 5)
    job = await store.claim_memory_job(first.job_id, kinds)
    await store.fail_memory_job(job.job_id, job.attempt, JobFailure.from_exception(PermanentFailure("失败")))
    second, = await store.scan_memory_jobs(kinds, 5)
    claimed = await store.claim_memory_job(second.job_id, kinds)

    async def read_window(window_id, character_id):
        source = _make_window_source(window_id)
        return replace(source, turns=tuple(
            replace(turn, turn_id=f"{window_id}-{turn.turn_id}") for turn in source.turns
        ))

    processor = UserProfileInputProcessor(
        store, None, read_window, lambda _: _async_return(_make_character_profile()),
    )
    request = processor.build_extraction_request(await processor.prepare_user_profile(claimed))
    assert request.source_window_ids == ("win-1", "win-2")
    assert [item.turn_number for item in request.turn_evidences] == [1, 2, 3, 4]
    assert [item.turn_id for item in request.turn_evidences] == [
        "win-1-turn-1", "win-1-turn-2", "win-2-turn-1", "win-2-turn-2",
    ]
    return kinds, first, claimed, request


async def test_profile_retry_first_window_during_takeover(tmp_path):
    """后窗运行时重开首窗，空候选提交后两窗一起完成，首窗不再执行。"""
    async with open_sqlite(tmp_path / "profile_retry.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        kinds, first, second, request = await _claim_profile_batch(store)
        assert await store.retry_failed_window("win-1", kinds) == [first]
        assert await store.claim_memory_job(first.job_id, kinds) is None
        progress = UserProfileJobProgress(
            review_source=request.review_source(), drafts=(profile_draft(request.review_source()),),
        )
        result = await store.complete_memory_stage(second.job_id, second.attempt, progress)
        assert result is StageCommitResult.COMMITTED
        assert await store.claim_memory_job(first.job_id, kinds) is None
        async with db.db_session() as session:
            for job_id in (first.job_id, second.job_id):
                row = await session.get(MemoryJobRow, job_id)
                assert row.completed_by == second.job_id
        assert not await store.retry_failed_window("win-1", kinds)


@pytest.mark.parametrize("stage", ["generate", "review"])
async def test_profile_reclaim_discards_superseded_sources(tmp_path, stage):
    """首窗重试完成后，后窗不能重放旧采样或继续审核旧候选。"""
    async with open_sqlite(tmp_path / "profile_resume.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        kinds, first, second, request = await _claim_profile_batch(store)
        source = request.review_source()
        if stage == "generate":
            call = LlmCallProgress.start(request.system_prompt, request.payload, source.to_json(), 3)
            sample = LlmSample(call, 0)
            sample.turns = (LlmTurn("{}", "stop"),)
            assert await store.save_llm_feedback(second.job_id, second.attempt, sample)
        else:
            progress = UserProfileJobProgress(review_source=source, drafts=(profile_draft(
                source, {"category": "interests_tastes", "name": "茶", "statement": "喜欢茶。"},
            ),))
            assert await store.complete_memory_stage(second.job_id, second.attempt, progress) is StageCommitResult.COMMITTED
        await store.fail_memory_job(second.job_id, second.attempt, JobFailure.from_exception(TemporaryFailure("中断")))
        await store.retry_failed_window("win-1", kinds)
        reopened = await store.claim_memory_job(first.job_id, kinds)
        empty = UserProfileJobProgress(
            review_source=replace(source, source_window_ids=("win-1",)), drafts=(profile_draft(source),)
        )
        await store.complete_memory_stage(first.job_id, reopened.attempt, empty)
        async with db.transaction() as session:
            (await session.get(MemoryJobRow, second.job_id)).available_at = BackendTime.now()
        resumed = await store.claim_memory_job(second.job_id, kinds)
        assert resumed.stage == "generate"
        assert resumed.llm_call_progress is None
        assert await store.read_pending_user_profile_windows(second.job_id) == ("win-2",)
        assert await store.complete_memory_stage(second.job_id, resumed.attempt, replace(
            empty, review_source=source,
        )) is StageCommitResult.SOURCE_CHANGED


async def test_profile_reclaim_preserves_sampling_when_sources_unchanged(tmp_path):
    """前窗仍未完成，后窗退避后恢复已返回的采样，避免重复付费。"""
    async with open_sqlite(tmp_path / "profile_keep.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        kinds, first, second, request = await _claim_profile_batch(store)
        call = LlmCallProgress.start(request.system_prompt, request.payload, request.review_source().to_json(), 3)
        sample = LlmSample(call, 0)
        sample.turns = (LlmTurn("{}", "stop"),)
        assert await store.save_llm_feedback(second.job_id, second.attempt, sample)
        await store.fail_memory_job(second.job_id, second.attempt, JobFailure.from_exception(TemporaryFailure("中断")))
        async with db.transaction() as session:
            (await session.get(MemoryJobRow, second.job_id)).available_at = BackendTime.now()
        resumed = await store.claim_memory_job(second.job_id, kinds)
        assert resumed.llm_call_progress.samples["0"] == sample.turns
        # 旧版已完成的画像即使没有 completed_by 也不会再次补提。
        async with db.transaction() as session:
            (await session.get(MemoryJobRow, first.job_id)).state = "done"
        assert await store.read_pending_user_profile_windows(second.job_id) == ("win-2",)


async def _async_return(value):
    return value
