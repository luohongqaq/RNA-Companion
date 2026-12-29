"""验证 10.5 分支表迁移、双路并发编排、单路独立降级、断点跳过已完成分支与两段式合并总结。"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

from sqlalchemy import select, text

from contracts.character import CharacterProfile
from contracts.conversation import MessageCommand
from contracts.memory import UserProfileCategory, UserProfileStatus
from contracts.recall import RecallRequest, RecallStatus
from features.conversation import build_conversation_services, migrate as migrate_conversation
from features.memory import build_memory_snapshot_service, migrate as migrate_memory
from features.memory.domain.daily.document import DailyDocument, DailyMoment, MomentKind
from features.memory.domain.profile import UserProfileDocument
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.store.orm_models import (
    MemoryDailyRow,
    MemoryDocumentVersionRow,
    UserProfileFactRow,
)
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from features.recall import (
    RecallConfig,
    build_recall_progress_service,
    migrate as migrate_recall,
)
from features.recall.branches.memory.domain.execution import RecallStep
from features.recall.branches.memory.domain.numbering import MemoryNumbering, NumberedRecallItem
from features.recall.branches.memory.domain.progress import MemoryBranchProgress
from features.recall.branches.memory.domain.selection import MemoryFinalSelection
from features.recall.branches.memory.domain.tools import SelectedMemory, SelectionKind
from features.recall.branches.memory.memory_recall_service import MemoryRecallService
from features.recall.branches.memory.preflight_service import MemoryPreflightService
from features.recall.branches.memory.selection_service import MemorySelectionService
from features.recall.branches.memory.tools.executor import MemoryToolExecutor
from features.recall.branches.memory.tools.expand_handler import ExpandToolHandler
from features.recall.branches.memory.tools.finish_handler import FinishSelectionToolHandler
from features.recall.branches.memory.tools.keyword_search_handler import KeywordSearchToolHandler
from features.recall.branches.memory.tools.list_handler import ListToolHandler
from features.recall.branches.memory.tools.semantic_search_handler import SemanticSearchToolHandler
from features.recall.branches.user_profile.domain.numbering import (
    NumberedUserProfileItem,
    UserProfileNumbering,
)
from features.recall.branches.user_profile.domain.progress import UserProfileBranchProgress
from features.recall.branches.user_profile.domain.selection import (
    UserProfileFinalSelection,
    UserProfileSelectionOutcome,
)
from features.recall.branches.user_profile.domain.tools import (
    RecallUserProfileCategory,
    SelectedUserProfile,
)
from features.recall.branches.user_profile.selection_service import UserProfileSelectionService
from features.recall.branches.user_profile.user_profile_recall_service import UserProfileRecallService
from features.recall.input_processors import RecallContextInputProcessor
from features.recall.branches.memory.domain.preparation import QuerySource, RecallQueryRecord
from features.recall.domain.cursor import RecallCursorTable
from features.recall.domain.progress import (
    RecallBranch,
    RecallBranchProgress,
    RecallStage,
)
from features.recall.domain.selection import RecallReason, SelectionStepInput, SelectionStepResponse
from features.recall.domain.summary import RecallSummaryInput, RecallSummaryResponse
from features.recall.recall_service import RecallService
from features.recall.recall_summary_service import RecallSummaryService
from features.recall.script.module_db_schema import _V1
from features.recall.store.orm_models import RecallBranchProgressRow, RecallStepRow
from features.recall.writer import RecallWriter
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite
from shared.llm import LlmToolCall


_BASE_TIME = datetime(2026, 8, 20, 10, 0, tzinfo=timezone.utc)


class _SimpleCounter:
    def count(self, text_value: str) -> int:
        return max(1, len(text_value))

    def find_prefix_end(self, text_value: str, token_limit: int) -> int:
        return min(len(text_value), max(0, token_limit))


def _character() -> CharacterProfile:
    return CharacterProfile("小雨", "阿风", "温柔但直接的伙伴", "自然对话")


async def _seed_daily_and_profile(db, *, character_id: str = "char_dual") -> int:
    """在同一角色快照中写入 1 篇日记和 1 条有效用户画像。"""
    daily_doc = DailyDocument(
        memory_date=date(2026, 8, 18),
        source_window_ids=("win-1",),
        title="方案讨论",
        memorable_moments=(
            DailyMoment(
                kind=MomentKind.RELATIONSHIP,
                text="8月18日一起讨论了新方案架构，敲定了第一版模块边界。",
                source_turn_ids=("turn-1",),
            ),
        ),
    )
    profile_doc = UserProfileDocument(
        fact_id="pf-1",
        character_id=character_id,
        category=UserProfileCategory.COMMUNICATION_STYLE,
        name="偏好先给结论",
        statement="讨论技术方案时希望先给核心结论再展开细节。",
        acquired_at=_BASE_TIME,
        rationale="能快速抓住重点，节省沟通时间。",
        usage_scenarios=("讨论架构或改方案时",),
        evidence_turn_ids=("turn-1",),
        evidence_quotes=("原话：别绕弯子先说结论",),
        status=UserProfileStatus.ACTIVE,
    )
    async with db.transaction() as session:
        session.add(MemoryDocumentVersionRow(
            document_id="daily-0818",
            revision=1,
            kind="daily",
            parent_revision=None,
            content_hash=daily_doc.content_hash(),
            document_json=daily_doc.to_json(),
            format_version=1,
            created_at=_BASE_TIME,
        ))
        session.add(UserProfileFactRow(
            fact_id="pf-1",
            character_id=character_id,
            category=UserProfileCategory.COMMUNICATION_STYLE.value,
            name=profile_doc.name,
            status=UserProfileStatus.ACTIVE.value,
            current_revision=1,
            content_hash=profile_doc.content_hash(),
            first_seen_at=_BASE_TIME,
            acquired_at=_BASE_TIME,
            created_at=_BASE_TIME,
            updated_at=_BASE_TIME,
        ))
        session.add(MemoryDocumentVersionRow(
            document_id="pf-1",
            revision=1,
            kind="profile",
            parent_revision=None,
            content_hash=profile_doc.content_hash(),
            document_json=profile_doc.to_json(),
            format_version=1,
            created_at=_BASE_TIME,
        ))
        return await SnapshotUpdating(session).run(
            character_id,
            (
                MemorySnapshotChange(
                    SnapshotMemoryType.DAILY, "daily-0818", 1,
                    memory_date=date(2026, 8, 18), updated_at=_BASE_TIME,
                ),
                MemorySnapshotChange(
                    SnapshotMemoryType.PROFILE, "pf-1", 1, updated_at=_BASE_TIME,
                ),
            ),
            now=_BASE_TIME,
        )


class _DualBranchScriptedWriter(RecallWriter):
    """区分长期记忆选材与用户画像选材工具调用，并记录总结模型收到的载荷。"""

    def __init__(self, *, verify_concurrency: bool = False) -> None:
        self._verify_concurrency = verify_concurrency
        self._memory_entered = asyncio.Event()
        self._profile_entered = asyncio.Event()
        self.observed_overlap = False
        self.summary_payloads: list[dict] = []

    async def generate_preflight_query(self, preflight_query_input) -> RecallQueryRecord:
        return RecallQueryRecord(query=None, source=QuerySource.MODEL)

    async def request_selection_step(self, step_input: SelectionStepInput) -> SelectionStepResponse:
        tool_names = {tool["function"]["name"] for tool in step_input.tools}
        if "finish_user_profile_selection" in tool_names:
            if self._verify_concurrency:
                self._profile_entered.set()
                await asyncio.wait_for(self._memory_entered.wait(), timeout=2.0)
                self.observed_overlap = True
            return SelectionStepResponse(
                tool_calls=(
                    LlmToolCall(
                        id="call-prof-finish",
                        name="finish_user_profile_selection",
                        arguments=json.dumps({
                            "reason_code": "selected",
                            "selected": [{"id": 1, "reason": "讨论方案应先给结论"}],
                            "selection_summary": "他讨论方案时偏好先看结论。",
                            "unresolved": ["我不确定他希望看多详细的例子。"],
                        }, ensure_ascii=False),
                    ),
                ),
            )
        # 长期记忆分支：第一步读日记，第二步交卷。
        has_tool_msg = any(msg.role == "tool" for msg in step_input.messages)
        if not has_tool_msg:
            if self._verify_concurrency:
                self._memory_entered.set()
                await asyncio.wait_for(self._profile_entered.wait(), timeout=2.0)
                self.observed_overlap = True
            return SelectionStepResponse(
                tool_calls=(
                    LlmToolCall(
                        id="call-mem-expand",
                        name="expand",
                        arguments=json.dumps({
                            "reason": "读取 8-18 方案讨论日记",
                            "kind": "daily",
                            "date": "2026-08-18",
                        }, ensure_ascii=False),
                    ),
                ),
            )
        return SelectionStepResponse(
            tool_calls=(
                LlmToolCall(
                    id="call-mem-finish",
                    name="finish_selection",
                    arguments=json.dumps({
                        "reason_code": "selected",
                        "selected": [{"kind": "daily", "id": 1, "reason": "8-18 方案讨论记录"}],
                        "selection_summary": "上次讨论过两个方案。",
                        "unresolved": ["我记不清最后选了哪个方案。"],
                    }, ensure_ascii=False),
                ),
            ),
        )

    async def generate_summary(self, summary_input: RecallSummaryInput) -> RecallSummaryResponse:
        self.summary_payloads.append(json.loads(summary_input.messages[1].content))
        return RecallSummaryResponse(
            content=(
                "## 长期画像与相处偏好\n- 讨论技术方案时先给核心结论再展开。\n\n"
                "## 事件发展\n- 8-18 已敲定第一版模块边界。"
            ),
            finish_reason="stop",
        )


def _build_services(
    *,
    db,
    writer: RecallWriter,
    user_profile_service: UserProfileSelectionService | None,
):
    progress_service = build_recall_progress_service(db)
    snapshot_service = build_memory_snapshot_service(db)
    conv_services = build_conversation_services(db)
    counter = _SimpleCounter()
    config = RecallConfig(_env_file=None)

    async def _empty_search(_):
        return ()

    from features.recall.branches.memory.material_reader import RecallMaterialReader
    material_reader = RecallMaterialReader(
        snapshot_service.get_snapshot_event_card,
        snapshot_service.get_snapshot_topic,
        counter,
    )
    semantic_handler = SemanticSearchToolHandler(
        search_memories=_empty_search,
        material_reader=material_reader,
        counter=counter,
        config=config,
    )
    keyword_handler = KeywordSearchToolHandler(
        search_dailies=snapshot_service.search_snapshot_dailies,
        search_event_cards=snapshot_service.search_snapshot_event_cards,
        search_topic_day_blocks=snapshot_service.search_snapshot_topic_day_blocks,
        counter=counter,
        config=config,
    )
    list_handler = ListToolHandler(
        list_daily_details=snapshot_service.list_snapshot_daily_details,
        list_event_cards=snapshot_service.list_snapshot_event_cards,
        list_topic_overviews=snapshot_service.list_snapshot_topic_overviews,
        counter=counter,
        config=config,
    )
    expand_handler = ExpandToolHandler(
        read_daily=snapshot_service.get_snapshot_daily,
        read_daily_by_date=snapshot_service.get_snapshot_daily_by_date,
        read_event_card=snapshot_service.get_snapshot_event_card,
        read_topic_timeline=snapshot_service.read_snapshot_topic_timeline,
        counter=counter,
        config=config,
    )
    finish_handler = FinishSelectionToolHandler(config=config)
    executor = MemoryToolExecutor(
        semantic_search_handler=semantic_handler,
        keyword_search_handler=keyword_handler,
        list_handler=list_handler,
        expand_handler=expand_handler,
        finish_handler=finish_handler,
    )
    preflight = MemoryPreflightService(
        read_snapshot_coverage=snapshot_service.read_snapshot_coverage,
        writer=writer,
        semantic_search_handler=None,
        config=config,
    )
    memory_selection = MemorySelectionService(
        writer=writer,
        tool_executor=executor,
        progress_service=progress_service,
        config=config,
    )
    summary_service = RecallSummaryService(
        read_daily=snapshot_service.get_snapshot_daily,
        read_daily_by_date=snapshot_service.get_snapshot_daily_by_date,
        read_event_card=snapshot_service.get_snapshot_event_card,
        read_topic=snapshot_service.get_snapshot_topic,
        read_user_profile=snapshot_service.get_snapshot_user_profile,
        writer=writer,
        counter=counter,
        config=config,
    )
    memory_recall_service = MemoryRecallService(
        progress_service=progress_service,
        preflight_service=preflight,
        selection_service=memory_selection,
        list_recent_adopted_turn_ids=conv_services.context.list_recent_adopted_turn_ids,
        clock=lambda: _BASE_TIME,
    )
    user_profile_recall_service = (
        UserProfileRecallService(
            progress_service=progress_service,
            selection_service=user_profile_service,
            clock=lambda: _BASE_TIME,
        )
        if user_profile_service is not None
        else None
    )
    context_input_processor = RecallContextInputProcessor(
        get_turn_context=conv_services.context.get_turn_context,
        read_profile=AsyncMock(return_value=_character()),
    )
    recall_service = RecallService(
        progress_service=progress_service,
        context_input_processor=context_input_processor,
        memory_recall_service=memory_recall_service,
        user_profile_recall_service=user_profile_recall_service,
        summary_service=summary_service,
        get_conversation=conv_services.context.get_conversation,
        read_snapshot_version=snapshot_service.get_snapshot_version,
        clock=lambda: _BASE_TIME,
    )
    return recall_service, progress_service, snapshot_service, conv_services


async def test_v1_to_v2_migration_preserves_memory_steps_and_isolates_branches(tmp_path: Path):
    """从 V1 升级到 V2 时历史 recall_steps 归入 branch='memory'，且双分支同 step_index 互不冲突。"""
    async with open_sqlite(tmp_path / "migrate_v2.db") as db:
        # 先仅应用 V1 建表并写入旧格式数据。
        await SchemaMigrator(db).apply((ModuleSchema(name="recall", versions=(_V1,)),))
        async with db.transaction() as session:
            await session.execute(text("""
                INSERT INTO turn_recall_progress (
                    recall_id, character_id, conversation_id, turn_id, input_version,
                    job_id, retry_count, execution_epoch, run_status, stage,
                    snapshot_version, search_deadline_at, query_json, item_numbering_json,
                    cursor_table_json, selection_json, created_at, updated_at
                ) VALUES (
                    'r-old', 'c1', 'conv1', 't1', 1,
                    'j1', 0, 1, 'running', 'exploring',
                    1, '2026-08-20T10:01:00+00:00',
                    '{"query": "旧查询", "source": "model", "fallback_reason": null}',
                    '[]', '[]', NULL,
                    '2026-08-20T10:00:00+00:00', '2026-08-20T10:00:00+00:00'
                )
            """))
            await session.execute(text("""
                INSERT INTO recall_steps (
                    recall_id, step_index, assistant_output_json, tool_executions_json, created_at
                ) VALUES (
                    'r-old', 1, '{"assistant_text": "old"}', '[]', '2026-08-20T10:00:05+00:00'
                )
            """))

        # 执行 V1 -> V2 -> V3 迁移。
        await migrate_recall(db)
        progress_service = build_recall_progress_service(db)

        # 向同一 (recall_id='r-old', step_index=1) 写入 user_profile 分支步骤，不应主键冲突。
        await progress_service.save_recall_step(
            "r-old",
            execution_epoch=1,
            step=RecallStep(step_index=1, assistant_text="profile-step"),
            branch=RecallBranch.USER_PROFILE,
            now=_BASE_TIME,
        )
        profile_progress = UserProfileBranchProgress().with_selection(
            final_selection=UserProfileFinalSelection(reason=RecallReason.NO_MEMORY_NEEDED),
        )
        await progress_service.save_branch_progress(
            "r-old",
            execution_epoch=1,
            branch_progress=profile_progress.to_branch_progress(),
            now=_BASE_TIME,
        )

        async with db.db_session() as session:
            step_rows = (await session.scalars(
                select(RecallStepRow).order_by(RecallStepRow.branch.asc())
            )).all()
            assert [(row.branch, row.step_index) for row in step_rows] == [
                ("memory", 1),
                ("user_profile", 1),
            ]
            branch_row = await session.get(RecallBranchProgressRow, ("r-old", "user_profile"))
            assert branch_row is not None and branch_row.degraded == 0

        # 恢复时双分支步骤分别装配在各自 RecallBranchProgress.steps 中，且旧主表 query_json 已迁入 memory 分支。
        resumed = await progress_service.claim_or_resume_progress(
            "c1",
            RecallRequest(conversation_id="conv1", turn_id="t1", input_version=1, job_id="j1", retry_count=1),
            now=_BASE_TIME,
        )
        memory_resumed = MemoryBranchProgress.from_branch_progress(
            resumed.branch_progress(RecallBranch.MEMORY),
        )
        profile_resumed = UserProfileBranchProgress.from_branch_progress(
            resumed.branch_progress(RecallBranch.USER_PROFILE),
        )
        assert memory_resumed.query_record == RecallQueryRecord(query="旧查询", source=QuerySource.MODEL)
        assert len(memory_resumed.steps) == 1
        assert memory_resumed.steps[0].assistant_text == "old"
        assert len(profile_resumed.steps) == 1
        assert profile_resumed.steps[0].assistant_text == "profile-step"


async def test_dual_branch_concurrent_execution_and_two_section_summary(tmp_path: Path):
    """长期记忆与用户画像两路并发执行不叠加耗时，最终合并送入单次两段式总结。"""
    async with open_sqlite(tmp_path / "dual_ok.db") as db:
        await migrate_memory(db)
        await migrate_conversation(db)
        await migrate_recall(db)
        await _seed_daily_and_profile(db)

        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)
        writer = _DualBranchScriptedWriter(verify_concurrency=True)
        user_profile_service = UserProfileSelectionService(
            writer=writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None),
        )
        recall_service, _, _, conv_services = _build_services(
            db=db, writer=writer, user_profile_service=user_profile_service,
        )

        opened = await conv_services.conversations.open_conversation("char_dual")
        accepted = await conv_services.messages.accept_message(
            opened.conversation.conversation_id,
            MessageCommand(content="8月18日的方案边界怎么改，直接说结论", request_id="req-1"),
        )

        result = await recall_service.recall(RecallRequest(
            conversation_id=opened.conversation.conversation_id,
            turn_id=accepted.turn_id,
            input_version=1,
            job_id="job-1",
            retry_count=0,
        ))

        assert result.status is RecallStatus.READY
        assert writer.observed_overlap is True
        assert "长期画像与相处偏好" in result.summary
        assert "事件发展" in result.summary
        assert result.summary.endswith(
            "## 我还不能确认的细节\n- 我记不清最后选了哪个方案。\n- 我不确定他希望看多详细的例子。"
        )
        assert len(writer.summary_payloads) == 1
        assert "SELECTION_UNRESOLVED" not in writer.summary_payloads[0]
        assert "MEMORIES" in writer.summary_payloads[0]
        assert "USER_PROFILES" in writer.summary_payloads[0]
        assert writer.summary_payloads[0]["MEMORY_SELECTION_SUMMARY"] == "上次讨论过两个方案。"
        assert writer.summary_payloads[0]["USER_PROFILE_SELECTION_SUMMARY"] == "他讨论方案时偏好先看结论。"
        assert "偏好先给结论" in writer.summary_payloads[0]["USER_PROFILES"]
        assert "方案讨论" in writer.summary_payloads[0]["MEMORIES"]


async def test_deadlines_persist_only_completed_selections(tmp_path: Path, caplog):
    """用真实 SQLite 验证总结超时和单分支卡住后，回复仍能回读已完成的判断。"""
    caplog.set_level("INFO", logger="rna_companion.recall")
    async with open_sqlite(tmp_path / "deadline.db") as db:
        await migrate_memory(db)
        await migrate_conversation(db)
        await migrate_recall(db)
        await _seed_daily_and_profile(db)
        snapshot = build_memory_snapshot_service(db)
        progress = build_recall_progress_service(db)
        writer = _DualBranchScriptedWriter()
        profiles = UserProfileSelectionService(
            writer=writer, list_user_profiles=snapshot.list_snapshot_user_profiles,
            count_by_category=snapshot.count_user_profiles_by_category,
            progress_service=progress, config=RecallConfig(_env_file=None),
        )
        service, _, _, conversations = _build_services(db=db, writer=writer, user_profile_service=profiles)
        opened = await conversations.conversations.open_conversation("char_dual")
        conversation_id = opened.conversation.conversation_id
        service._summary_service._config = RecallConfig(_env_file=None, summary_timeout_seconds=0.05)

        async def stall(*args, **kwargs):
            await asyncio.sleep(60)

        # 连领取前的对话读取都卡住时，不生成虚假的召回编号。
        original_get_conversation = service._get_conversation
        service._get_conversation = stall
        service._total_timeout_seconds = 0.05
        async with asyncio.timeout(1):
            assert await service.recall(RecallRequest(conversation_id, "slow-turn", 1, "slow-job", 0)) is None
        service._get_conversation = original_get_conversation
        assert "recall.interrupted operation=read_conversation" in caplog.text
        assert "recall.deadline_exceeded turn_id=slow-turn" in caplog.text
        service._total_timeout_seconds = 20
        writer.generate_summary = stall
        for case in ("summary", "overall_summary", "profile"):
            caplog.clear()
            if case == "overall_summary":
                service._total_timeout_seconds = 1.0
                service._summary_service._config = RecallConfig(_env_file=None, summary_timeout_seconds=5)
            if case == "profile":
                service._total_timeout_seconds = 1.0
                service._user_profile_recall_service.recall = stall
            accepted = await conversations.messages.accept_message(
                conversation_id, MessageCommand(content="8月18日的方案边界怎么改，直接说结论", request_id=case),
            )
            request = RecallRequest(
                conversation_id=conversation_id, turn_id=accepted.turn_id, input_version=accepted.input_version,
                job_id=case, retry_count=0,
            )
            async with asyncio.timeout(3):
                result = await service.recall(request)
            assert result.status is RecallStatus.READY
            assert "上次讨论过两个方案。" in result.summary
            assert ("他讨论方案时偏好先看结论。" in result.summary) == (case != "profile")
            fallback = next(message for message in caplog.messages if message.startswith("recall.summary_fallback"))
            assert f"recall_id={result.recall_id}" in fallback
            assert f"turn_id={accepted.turn_id}" in fallback
            assert "branch=summary" in fallback
            expected_count = 1 if case == "profile" else 2
            assert f"delivered_branches={expected_count}" in fallback
            if case == "profile":
                assert "stage=selection memory_cancelled=False user_profile_cancelled=True" in caplog.text
            elif case == "overall_summary":
                assert "recall.work_timeout stage=summary" in caplog.text
            else:
                assert "error_type=SummaryTimeout" in fallback
            assert await progress.read_recall_result(conversation_id, accepted.turn_id, request.input_version) == result


async def test_user_profile_branch_failure_degrades_independently(tmp_path: Path, caplog):
    """用户画像分支异常时独立降级为空画像，不阻断长期记忆分支与最终总结。"""
    async with open_sqlite(tmp_path / "prof_fail.db") as db:
        await migrate_memory(db)
        await migrate_conversation(db)
        await migrate_recall(db)
        await _seed_daily_and_profile(db)

        writer = _DualBranchScriptedWriter()
        broken_profile_service = AsyncMock(spec=UserProfileSelectionService)
        broken_profile_service.select_user_profiles.side_effect = RuntimeError("profile service exploded")

        recall_service, _, _, conv_services = _build_services(
            db=db, writer=writer, user_profile_service=broken_profile_service,
        )
        opened = await conv_services.conversations.open_conversation("char_dual")
        accepted = await conv_services.messages.accept_message(
            opened.conversation.conversation_id,
            MessageCommand(content="8月18日的方案边界怎么改", request_id="req-2"),
        )

        result = await recall_service.recall(RecallRequest(
            conversation_id=opened.conversation.conversation_id,
            turn_id=accepted.turn_id,
            input_version=1,
            job_id="job-2",
            retry_count=0,
        ))

        assert result.status is RecallStatus.READY
        assert len(writer.summary_payloads) == 1
        failure = next(message for message in caplog.messages if message.startswith("recall.user_profile_branch_degraded"))
        assert "branch=user_profile" in failure and "error=RuntimeError" in failure
        assert f"turn_id={accepted.turn_id}" in failure and f"recall_id={result.recall_id}" in failure
        assert "location=" in failure and "profile service exploded" not in caplog.text
        assert "USER_PROFILES" not in writer.summary_payloads[0]
        assert result.summary.endswith("## 我还不能确认的细节\n- 我记不清最后选了哪个方案。")
        assert "方案讨论" in writer.summary_payloads[0]["MEMORIES"]

        async with db.db_session() as session:
            row = await session.get(RecallBranchProgressRow, (result.recall_id, "user_profile"))
            assert row is not None
            assert row.degraded == 1
            assert row.error_type == "RuntimeError"


async def test_memory_branch_failure_allows_user_profile_branch_to_summarize(tmp_path: Path):
    """长期记忆分支异常降级时，命中的用户画像分支仍可照常送入总结产出 READY 结果。"""
    async with open_sqlite(tmp_path / "mem_fail.db") as db:
        await migrate_memory(db)
        await migrate_conversation(db)
        await migrate_recall(db)
        await _seed_daily_and_profile(db)

        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)
        writer = _DualBranchScriptedWriter()
        user_profile_service = UserProfileSelectionService(
            writer=writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None),
        )
        recall_service, _, _, conv_services = _build_services(
            db=db, writer=writer, user_profile_service=user_profile_service,
        )
        # 注入长期记忆预检索异常，验证用户画像分支不受波及。
        recall_service._memory_recall_service._preflight_service = AsyncMock()
        recall_service._memory_recall_service._preflight_service.prepare.side_effect = RuntimeError(
            "memory preflight boom"
        )

        opened = await conv_services.conversations.open_conversation("char_dual")
        accepted = await conv_services.messages.accept_message(
            opened.conversation.conversation_id,
            MessageCommand(content="帮我直接说说怎么改", request_id="req-3"),
        )

        result = await recall_service.recall(RecallRequest(
            conversation_id=opened.conversation.conversation_id,
            turn_id=accepted.turn_id,
            input_version=1,
            job_id="job-3",
            retry_count=0,
        ))

        assert result.status is RecallStatus.READY
        assert result.summary.endswith("## 我还不能确认的细节\n- 我不确定他希望看多详细的例子。")
        assert len(writer.summary_payloads) == 1
        assert "USER_PROFILES" in writer.summary_payloads[0]
        assert "偏好先给结论" in writer.summary_payloads[0]["USER_PROFILES"]

        async with db.db_session() as session:
            mem_row = await session.get(RecallBranchProgressRow, (result.recall_id, "memory"))
            prof_row = await session.get(RecallBranchProgressRow, (result.recall_id, "user_profile"))
            assert mem_row is not None and mem_row.degraded == 1
            assert prof_row is not None and prof_row.degraded == 0


async def test_resume_skips_already_completed_user_profile_branch(tmp_path: Path):
    """崩溃恢复时已落库终选的用户画像分支直接跳过，不重复调用模型，直接复用结果进入总结。"""
    async with open_sqlite(tmp_path / "resume_branch.db") as db:
        await migrate_memory(db)
        await migrate_conversation(db)
        await migrate_recall(db)
        version = await _seed_daily_and_profile(db)

        writer = _DualBranchScriptedWriter()
        never_called_profile_service = AsyncMock(spec=UserProfileSelectionService)
        never_called_profile_service.select_user_profiles.side_effect = AssertionError(
            "已交卷的用户画像分支恢复时不得重复执行"
        )
        recall_service, progress_service, _, conv_services = _build_services(
            db=db, writer=writer, user_profile_service=never_called_profile_service,
        )
        opened = await conv_services.conversations.open_conversation("char_dual")
        accepted = await conv_services.messages.accept_message(
            opened.conversation.conversation_id,
            MessageCommand(content="继续聊方案", request_id="req-4"),
        )

        # 模拟上次执行已固定快照、完成双路选材，但在总结前崩溃。
        request = RecallRequest(
            conversation_id=opened.conversation.conversation_id,
            turn_id=accepted.turn_id,
            input_version=1,
            job_id="job-4",
            retry_count=0,
        )
        claimed = await progress_service.claim_or_resume_progress("char_dual", request, now=_BASE_TIME)
        await progress_service.pin_snapshot_version(
            claimed.recall_id, execution_epoch=claimed.execution_epoch, snapshot_version=version, now=_BASE_TIME,
        )
        memory_branch = MemoryBranchProgress().with_selection(
            numbering=MemoryNumbering(items=(
                NumberedRecallItem(
                    item_id=1, kind=SelectionKind.DAILY, document_id="daily-0818",
                    revision=1, title="方案讨论", acquire_date=date(2026, 8, 18),
                ),
            )),
            final_selection=MemoryFinalSelection(
                reason=RecallReason.SELECTED,
                selected=(SelectedMemory(kind=SelectionKind.DAILY, id=1, reason="方案讨论"),),
            ),
        )
        await progress_service.save_branch_progress(
            claimed.recall_id,
            execution_epoch=claimed.execution_epoch,
            branch_progress=memory_branch.to_branch_progress(),
            now=_BASE_TIME,
        )
        saved_numbering = UserProfileNumbering(items=(
            NumberedUserProfileItem(
                item_id=1, fact_id="pf-1", revision=1,
                category=RecallUserProfileCategory.COMMUNICATION_STYLE, name="偏好先给结论",
            ),
        ))
        saved_selection = UserProfileFinalSelection(
            reason=RecallReason.SELECTED,
            selected=(SelectedUserProfile(id=1, reason="恢复复用"),),
        )
        profile_branch = UserProfileBranchProgress().with_selection(
            numbering=saved_numbering,
            cursor_table=RecallCursorTable(),
            final_selection=saved_selection,
        )
        await progress_service.save_branch_progress(
            claimed.recall_id,
            execution_epoch=claimed.execution_epoch,
            branch_progress=profile_branch.to_branch_progress(),
            now=_BASE_TIME,
        )

        # 重试恢复执行：不应重新调用 user_profile_selection_service，直接进入总结。
        result = await recall_service.recall(RecallRequest(
            conversation_id=opened.conversation.conversation_id,
            turn_id=accepted.turn_id,
            input_version=1,
            job_id="job-4",
            retry_count=1,
        ))
        assert result.status is RecallStatus.READY
        never_called_profile_service.select_user_profiles.assert_not_called()
        assert len(writer.summary_payloads) == 1
        assert "偏好先给结论" in writer.summary_payloads[0]["USER_PROFILES"]
        assert "方案讨论" in writer.summary_payloads[0]["MEMORIES"]


async def test_user_profile_materialization_failure_does_not_abort_memory_summary(tmp_path: Path):
    """两路选材均成功但读取用户画像正文抛异常时，画像独立降级，长期记忆仍正常进入总结返回 READY。"""
    async with open_sqlite(tmp_path / "profile_read_fail.db") as db:
        await migrate_memory(db)
        await migrate_conversation(db)
        await migrate_recall(db)
        await _seed_daily_and_profile(db)

        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)
        writer = _DualBranchScriptedWriter()
        user_profile_service = UserProfileSelectionService(
            writer=writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None),
        )
        recall_service, _, _, conv_services = _build_services(
            db=db, writer=writer, user_profile_service=user_profile_service,
        )
        # 模拟总结阶段读取用户画像正文时抛出异常。
        recall_service._summary_service._input_processor._read_user_profile = AsyncMock(
            side_effect=RuntimeError("profile storage read boom"),
        )

        opened = await conv_services.conversations.open_conversation("char_dual")
        accepted = await conv_services.messages.accept_message(
            opened.conversation.conversation_id,
            MessageCommand(content="继续聊方案架构", request_id="req-read-fail"),
        )

        result = await recall_service.recall(RecallRequest(
            conversation_id=opened.conversation.conversation_id,
            turn_id=accepted.turn_id,
            input_version=1,
            job_id="job-read-fail",
            retry_count=0,
        ))

        assert result.status is RecallStatus.READY
        assert len(writer.summary_payloads) == 1
        assert "方案讨论" in writer.summary_payloads[0]["MEMORIES"]
        assert "USER_PROFILES" not in writer.summary_payloads[0]


async def test_user_profile_timeout_marks_branch_degraded_while_memory_summarizes(tmp_path: Path):
    """画像模型连续超时时，数据库正确标记 branch='user_profile' degraded=1，同时长期记忆正常总结。"""
    async with open_sqlite(tmp_path / "profile_timeout_degraded.db") as db:
        await migrate_memory(db)
        await migrate_conversation(db)
        await migrate_recall(db)
        await _seed_daily_and_profile(db)

        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)

        class _ProfileTimeoutWriter(_DualBranchScriptedWriter):
            async def request_selection_step(self, step_input: SelectionStepInput) -> SelectionStepResponse:
                tool_names = {tool["function"]["name"] for tool in step_input.tools}
                if "finish_user_profile_selection" in tool_names:
                    raise asyncio.TimeoutError()
                return await super().request_selection_step(step_input)

        writer = _ProfileTimeoutWriter()
        user_profile_service = UserProfileSelectionService(
            writer=writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None),
        )
        recall_service, _, _, conv_services = _build_services(
            db=db, writer=writer, user_profile_service=user_profile_service,
        )

        opened = await conv_services.conversations.open_conversation("char_dual")
        accepted = await conv_services.messages.accept_message(
            opened.conversation.conversation_id,
            MessageCommand(content="继续聊方案架构", request_id="req-timeout"),
        )

        result = await recall_service.recall(RecallRequest(
            conversation_id=opened.conversation.conversation_id,
            turn_id=accepted.turn_id,
            input_version=1,
            job_id="job-timeout",
            retry_count=0,
        ))

        assert result.status is RecallStatus.READY
        assert len(writer.summary_payloads) == 1
        assert "方案讨论" in writer.summary_payloads[0]["MEMORIES"]

        async with db.db_session() as session:
            prof_row = await session.get(RecallBranchProgressRow, (result.recall_id, "user_profile"))
            assert prof_row is not None
            assert prof_row.degraded == 1
            assert prof_row.progress_json["final_selection"]["reason"] == "incomplete"
