"""验证 09.8a 在线记忆召回顶层编排与 Conversation/Reply 全链路接线。"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from contracts.character import CharacterProfile, CharacterVisuals, VisualOption
from contracts.conversation import MessageCommand
from contracts.memory import (
    DailyMemoryContent,
    DailyMemoryDetail,
    DailyMemoryDetailPage,
    DailyMomentView,
    EventCardMemorySearchPage,
    MemorySnapshotCoverage,
    MemorySnapshotVersion,
    TopicDayBlockSearchPage,
)
from contracts.recall import RecallRequest, RecallStatus
from features.conversation import (
    ReplyJobExecutor,
    build_conversation_services,
    migrate as migrate_conversation,
)
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from features.conversation.reply_processing import ReplyJobSource
from features.recall import (
    RecallConfig,
    RecallService,
    build_recall_progress_service,
    migrate as migrate_recall,
)
from features.recall.branches.memory.domain.preparation import (
    PreflightQueryInput,
    QuerySource,
    RecallQueryRecord,
)
from features.recall.branches.memory.domain.numbering import MemoryNumbering
from features.recall.branches.memory.domain.progress import MemoryBranchProgress
from features.recall.domain.progress import RecallOwnershipLostError, RecallStage
from features.recall.branches.memory.domain.selection import MemoryFinalSelection
from features.recall.domain.selection import RecallReason, SelectionStepInput, SelectionStepResponse
from features.recall.domain.summary import RecallSummaryInput, RecallSummaryResponse
from features.recall.branches.memory.domain.tools import SelectedMemory, SelectionKind
from features.recall.branches.memory.material_reader import RecallMaterialReader
from features.recall.branches.memory.memory_recall_service import MemoryRecallService
from features.recall.branches.memory.preflight_service import MemoryPreflightService
from features.recall.branches.memory.selection_service import MemorySelectionService
from features.recall.input_processors import RecallContextInputProcessor
from features.recall.recall_summary_service import RecallSummaryService
from features.recall.writer import RecallWriter
from features.recall.branches.memory.tools.executor import MemoryToolExecutor
from features.recall.branches.memory.tools.expand_handler import ExpandToolHandler
from features.recall.branches.memory.tools.finish_handler import FinishSelectionToolHandler
from features.recall.branches.memory.tools.keyword_search_handler import KeywordSearchToolHandler
from features.recall.branches.memory.tools.list_handler import ListToolHandler
from features.recall.branches.memory.tools.semantic_search_handler import SemanticSearchToolHandler
from features.reply import ReplyService
from features.reply.domain.reply_input import ReplyInput
from features.reply.input_processor import ReplyInputProcessor
from features.reply.prompts import RECALL_MEMORY_LABEL
from features.reply.stub_writer import StubReplyWriter
from infrastructure.jobs import JobRunner
from infrastructure.sqlite import open_sqlite
from shared.jobs import REPLY_LEASE
from shared.llm import LlmToolCall
from shared.time import BackendTime

_NOW = datetime(2026, 8, 25, 10, 0, tzinfo=timezone.utc)


class _SimpleCounter:
    version = "test-counter-v1"

    def count(self, text: str) -> int:
        return len(text)

    def count_messages(self, messages: tuple[tuple[str, str], ...]) -> int:
        return sum(len(role) + len(content) for role, content in messages)

    def find_prefix_end(self, text: str, max_tokens: int) -> int:
        return min(len(text), max(0, max_tokens))


class _ScriptedRecallGateway(RecallWriter):
    """按脚本响应首轮查询、选材工具步与总结的测试网关。"""

    def __init__(
        self,
        *,
        preflight_query: str | None = None,
        selection_steps: list[SelectionStepResponse] | None = None,
        summary_response: RecallSummaryResponse | BaseException | None = None,
    ) -> None:
        self._preflight_query = preflight_query
        self._selection_steps = list(selection_steps or [])
        self._summary_response = summary_response or RecallSummaryResponse(
            content="## 事件发展\n- 8-20 聊过周末去海边拍照的约定。",
            finish_reason="stop",
        )
        self.preflight_calls = 0
        self.selection_inputs: list[SelectionStepInput] = []
        self.summary_inputs: list[RecallSummaryInput] = []

    async def generate_preflight_query(
        self, preflight_query_input: PreflightQueryInput,
    ) -> RecallQueryRecord:
        self.preflight_calls += 1
        return RecallQueryRecord(query=self._preflight_query, source=QuerySource.MODEL)

    async def request_selection_step(
        self, step_input: SelectionStepInput,
    ) -> SelectionStepResponse:
        self.selection_inputs.append(step_input)
        return self._selection_steps.pop(0)

    async def generate_summary(
        self, summary_input: RecallSummaryInput,
    ) -> RecallSummaryResponse:
        self.summary_inputs.append(summary_input)
        if isinstance(self._summary_response, BaseException):
            raise self._summary_response
        return self._summary_response


def _make_profile() -> CharacterProfile:
    return CharacterProfile(
        name="安娜",
        user_appellation="阿龙",
        card="安娜是阿龙的好友。",
        system_prompt="以自然口吻回复。",
    )


def _make_visuals() -> CharacterVisuals:
    return CharacterVisuals(
        poses=(VisualOption(option_id="pose_1", name="默认站姿", description="自然站姿"),),
        expressions=(VisualOption(option_id="expr_1", name="微笑", description="温和微笑"),),
        default_pose_id="pose_1",
        default_expression_id="expr_1",
        default_background_id="bg_1",
        backgrounds=(),
        outfits=(),
        default_outfit_id="outfit_1",
        assets=(),
    )


def _make_daily() -> DailyMemoryDetail:
    day = date(2026, 8, 20)
    return DailyMemoryDetail(
        document_id="daily_0820",
        character_id="char_01",
        memory_date=day,
        title="海边拍照约定",
        revision=1,
        updated_at=_NOW,
        document=DailyMemoryContent(
            memory_date=day,
            title="海边拍照约定",
            memorable_moments=(DailyMomentView(kind="plan", text="约定下周末一起去海边拍照"),),
        ),
    )


def _build_recall_service(
    *,
    progress_service,
    context_service,
    gateway: RecallWriter,
    snapshot_version: int = 2,
    daily_detail: DailyMemoryDetail | None = None,
) -> RecallService:
    counter = _SimpleCounter()
    config = RecallConfig()
    daily = daily_detail or _make_daily()

    async def read_snapshot_version(character_id: str) -> MemorySnapshotVersion:
        return MemorySnapshotVersion(
            character_id=character_id,
            current_version=snapshot_version,
            oldest_available_version=1 if snapshot_version > 0 else 0,
        )

    async def read_snapshot_coverage(character_id: str, ver: int) -> MemorySnapshotCoverage:
        return MemorySnapshotCoverage(
            character_id=character_id,
            snapshot_version=ver,
            daily_count=1 if ver > 0 else 0,
            daily_earliest_date=daily.memory_date if ver > 0 else None,
            daily_latest_date=daily.memory_date if ver > 0 else None,
        )

    async def read_daily(character_id: str, ver: int, doc_id: str) -> DailyMemoryDetail:
        assert ver == snapshot_version and doc_id == daily.document_id
        return daily

    async def search_dailies(request) -> DailyMemoryDetailPage:
        assert request.snapshot_version == snapshot_version
        return DailyMemoryDetailPage(items=(daily,), next_cursor=None)

    material_reader = RecallMaterialReader(AsyncMock(), AsyncMock(), counter)
    semantic_handler = SemanticSearchToolHandler(
        search_memories=AsyncMock(return_value=()),
        material_reader=material_reader,
        counter=counter,
        config=config,
    )
    executor = MemoryToolExecutor(
        semantic_search_handler=semantic_handler,
        keyword_search_handler=KeywordSearchToolHandler(
            search_dailies=search_dailies,
            search_event_cards=AsyncMock(return_value=EventCardMemorySearchPage(items=(), next_cursor=None)),
            search_topic_day_blocks=AsyncMock(return_value=TopicDayBlockSearchPage(items=(), next_cursor=None)),
            counter=counter,
            config=config,
        ),
        list_handler=ListToolHandler(
            list_daily_details=AsyncMock(return_value=DailyMemoryDetailPage(items=(daily,), next_cursor=None)),
            list_event_cards=AsyncMock(),
            list_topic_overviews=AsyncMock(),
            counter=counter,
            config=config,
        ),
        expand_handler=ExpandToolHandler(
            read_daily=read_daily,
            read_daily_by_date=AsyncMock(return_value=daily),
            read_event_card=AsyncMock(),
            read_topic_timeline=AsyncMock(),
            counter=counter,
            config=config,
        ),
        finish_handler=FinishSelectionToolHandler(config=config),
    )

    return RecallService(
        progress_service=progress_service,
        context_input_processor=RecallContextInputProcessor(
            get_turn_context=context_service.get_turn_context,
            read_profile=AsyncMock(return_value=_make_profile()),
        ),
        memory_recall_service=MemoryRecallService(
            progress_service=progress_service,
            preflight_service=MemoryPreflightService(
                read_snapshot_coverage=read_snapshot_coverage,
                writer=gateway,
                semantic_search_handler=None,
                config=config,
            ),
            selection_service=MemorySelectionService(
                writer=gateway,
                tool_executor=executor,
                progress_service=progress_service,
                config=config,
            ),
            list_recent_adopted_turn_ids=context_service.list_recent_adopted_turn_ids,
        ),
        summary_service=RecallSummaryService(
            read_daily=read_daily,
            read_daily_by_date=AsyncMock(return_value=daily),
            read_event_card=AsyncMock(),
            read_topic=AsyncMock(),
            writer=gateway,
            counter=counter,
            config=config,
        ),
        get_conversation=context_service.get_conversation,
        read_snapshot_version=read_snapshot_version,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_full_conversation_recall_reply_pipeline_and_adopted_history(tmp_path: Path, restart: bool) -> None:
    """完整跑通 Conversation -> Recall -> Reply 四阶段，确认长期记忆冻结注入且仅已采用回合进入近期历史。"""
    async with open_sqlite(tmp_path / "pipeline.db") as db:
        await migrate_conversation(db)
        await migrate_recall(db)

        conv_services = build_conversation_services(db)
        reply_job_store = SQLiteReplyJobStore(db)
        progress_service = build_recall_progress_service(db)

        opened = await conv_services.conversations.open_conversation("char_01")
        conv_id = opened.conversation.conversation_id

        # 回合 1：发送消息并走完 RECALL -> PREPARE -> GENERATE -> ADOPT 全流程。
        accepted_1 = await conv_services.messages.accept_message(
            conv_id, MessageCommand(content="周末我们去海边拍照吧", request_id="c1"),
        )
        if restart:
            # 让真实派发器在选材期间停机。重领后仍须生成并注入下方断言的总结。
            selecting = asyncio.Event()

            class InterruptedGateway(_ScriptedRecallGateway):
                async def request_selection_step(self, step_input):
                    selecting.set()
                    await asyncio.Future()

            interrupted = _build_recall_service(
                progress_service=progress_service, context_service=conv_services.context,
                gateway=InterruptedGateway(),
            )
            runner = JobRunner(
                ReplyJobSource(reply_job_store),
                ReplyJobExecutor(reply_job_store, AsyncMock(), counter=_SimpleCounter(), run_recall=interrupted.recall),
            )
            await runner.start()
            try:
                await asyncio.wait_for(selecting.wait(), timeout=5)
            finally:
                await runner.stop()
            assert await progress_service.read_earliest_pinned_snapshot_version("char_01") is None
            for job_id, attempt in [(accepted_1.job_id, 1), ("different_job", 2)]:
                stale = RecallRequest(
                    conversation_id=conv_id, turn_id=accepted_1.turn_id,
                    input_version=accepted_1.input_version, job_id=job_id, retry_count=attempt,
                )
                with pytest.raises(RecallOwnershipLostError):
                    await progress_service.claim_or_resume_progress("char_01", stale, now=_NOW)
            assert await reply_job_store.reclaim_running_reply_jobs(BackendTime.now()) == 1

        claim_now = BackendTime.now()
        job_1 = await reply_job_store.claim_reply_job(
            accepted_1.job_id, claim_now, REPLY_LEASE.deadline(claim_now),
        )
        assert job_1 is not None

        gateway_1 = _ScriptedRecallGateway(
            selection_steps=[
                SelectionStepResponse(
                    tool_calls=(
                        LlmToolCall(
                            id="call_kw_1",
                            name="keyword_search",
                            arguments=json.dumps({
                                "reason": "查找海边拍照日记",
                                "literal_terms": ["海边"],
                                "kinds": ["daily"],
                            }, ensure_ascii=False),
                        ),
                    ),
                    finish_reason="tool_calls",
                ),
                SelectionStepResponse(
                    tool_calls=(
                        LlmToolCall(
                            id="call_fin_1",
                            name="finish_selection",
                            arguments=json.dumps({
                                "reason_code": "selected",
                                "selected": [{"kind": "daily", "id": 1, "reason": "记录了海边拍照约定"}],
                                "unresolved": [],
                                "next_turn_hint": "已确认8-20约定海边拍照",
                            }, ensure_ascii=False),
                        ),
                    ),
                    finish_reason="tool_calls",
                ),
            ],
        )
        recall_service_1 = _build_recall_service(
            progress_service=progress_service,
            context_service=conv_services.context,
            gateway=gateway_1,
        )
        reply_service = ReplyService(
            ReplyInputProcessor(
                ReplyInputProcessor.build_material_loader(
                    conv_services.context.get_conversation,
                    AsyncMock(return_value=_make_profile()),
                    AsyncMock(return_value=_make_visuals()),
                ),
                ReplyInputProcessor.build_context_loader(
                    conv_services.context.get_turn_context, None,
                ),
                _SimpleCounter(),
                read_recall_result=progress_service.read_recall_result,
            ),
            StubReplyWriter(),
        )

        executor_1 = ReplyJobExecutor(
            reply_job_store,
            reply_service,
            counter=_SimpleCounter(),
            run_recall=recall_service_1.recall,
        )
        await executor_1.execute(job_1)

        # 验证冻结输入包含【长期记忆】且从冻结 JSON 反序列化后完整保留 recall_summary。
        frozen_json = await reply_job_store.get_frozen_reply_input(job_1.job_id)
        assert frozen_json is not None
        frozen_input = ReplyInput.from_frozen_json(frozen_json)
        assert frozen_input.recall_summary == "## 事件发展\n- 8-20 聊过周末去海边拍照的约定。"
        assert any(
            msg.role == "system" and msg.content.startswith(RECALL_MEMORY_LABEL)
            for msg in frozen_input.messages
        )
        # 向下兼容旧版无 recall_summary 的冻结 JSON。
        legacy_payload = json.loads(frozen_json)
        legacy_payload.pop("recall_summary")
        assert ReplyInput.from_frozen_json(json.dumps(legacy_payload)).recall_summary is None

        # 确认回合 1 已被正式采用，进入已采用回合列表。
        adopted_turns = await conv_services.context.list_recent_adopted_turn_ids(conv_id)
        assert adopted_turns == (accepted_1.turn_id,)

        # 回合 2：新回合召回时，RECENT_SELECTIONS 应收到回合 1 的 next_turn_hint。
        accepted_2 = await conv_services.messages.accept_message(
            conv_id, MessageCommand(content="需要带三脚架吗？", request_id="c2"),
        )
        gateway_2 = _ScriptedRecallGateway(
            selection_steps=[
                SelectionStepResponse(
                    tool_calls=(
                        LlmToolCall(
                            id="call_fin_2",
                            name="finish_selection",
                            arguments=json.dumps({
                                "reason_code": "no_memory_needed",
                                "selected": [],
                                "unresolved": [],
                                "next_turn_hint": "",
                            }, ensure_ascii=False),
                        ),
                    ),
                    finish_reason="tool_calls",
                ),
            ],
        )
        recall_service_2 = _build_recall_service(
            progress_service=progress_service,
            context_service=conv_services.context,
            gateway=gateway_2,
        )
        result_2 = await recall_service_2.recall(
            RecallRequest(
                conversation_id=conv_id,
                turn_id=accepted_2.turn_id,
                input_version=1,
                job_id="job_2",
                retry_count=1,
            )
        )
        assert result_2.status is RecallStatus.EMPTY
        initial_user_payload = json.loads(gateway_2.selection_inputs[0].messages[1].content)
        assert len(initial_user_payload["RECENT_SELECTIONS"]) == 1
        assert initial_user_payload["RECENT_SELECTIONS"][0]["next_turn_hint"] == "已确认8-20约定海边拍照"
        # 回合 2 尚未被采用，因此不应出现在已采用列表中。
        assert await conv_services.context.list_recent_adopted_turn_ids(conv_id) == (accepted_1.turn_id,)


@pytest.mark.asyncio
async def test_empty_store_and_summarizing_resume_and_cancellation_release(tmp_path: Path) -> None:
    """覆盖空库直出、SUMMARIZING 断点直达总结，以及取消时释放快照版本引用。"""
    async with open_sqlite(tmp_path / "resume_cancel.db") as db:
        await migrate_conversation(db)
        await migrate_recall(db)

        conv_services = build_conversation_services(db)
        progress_service = build_recall_progress_service(db)
        opened = await conv_services.conversations.open_conversation("char_01")
        conv_id = opened.conversation.conversation_id
        accepted = await conv_services.messages.accept_message(
            conv_id, MessageCommand(content="你好呀", request_id="m1"),
        )

        # 1. 空记忆库（snapshot_version == 0）直接完成为 EMPTY，不调用任何模型。
        empty_gateway = _ScriptedRecallGateway()
        empty_service = _build_recall_service(
            progress_service=progress_service,
            context_service=conv_services.context,
            gateway=empty_gateway,
            snapshot_version=0,
        )
        empty_result = await empty_service.recall(
            RecallRequest(
                conversation_id=conv_id,
                turn_id=accepted.turn_id,
                input_version=1,
                job_id="job_empty",
                retry_count=1,
            )
        )
        assert empty_result.status is RecallStatus.EMPTY
        assert empty_gateway.preflight_calls == 0
        assert empty_gateway.selection_inputs == []
        assert empty_gateway.summary_inputs == []
        # 完成后快照引用已释放。
        assert await progress_service.read_earliest_pinned_snapshot_version("char_01") is None

        # 空版本固定后进程中断，恢复时仍应直接完成，不能多跑一次选材。
        interrupted = RecallRequest(
            conversation_id=conv_id, turn_id=accepted.turn_id, input_version=10,
            job_id="job_empty_resume", retry_count=1,
        )
        pending = await progress_service.claim_or_resume_progress("char_01", interrupted, now=_NOW)
        await progress_service.pin_snapshot_version(
            pending.recall_id, execution_epoch=pending.execution_epoch, snapshot_version=0, now=_NOW,
        )
        resumed = await empty_service.recall(interrupted)
        assert resumed.status is RecallStatus.EMPTY
        assert empty_gateway.preflight_calls == 0
        assert empty_gateway.selection_inputs == []
        assert empty_gateway.summary_inputs == []

        # 2. 停在 SUMMARIZING 阶段的断点恢复：跳过准备和选材，直接完成总结。
        request_resume = RecallRequest(
            conversation_id=conv_id,
            turn_id=accepted.turn_id,
            input_version=2,
            job_id="job_resume",
            retry_count=1,
        )
        seeded = await progress_service.claim_or_resume_progress("char_01", request_resume, now=_NOW)
        await progress_service.pin_snapshot_version(
            seeded.recall_id, execution_epoch=seeded.execution_epoch, snapshot_version=2, now=_NOW,
        )
        _, numbering = MemoryNumbering().assign(
            kind=SelectionKind.DAILY,
            document_id="daily_0820",
            revision=1,
            title="海边拍照约定",
            acquire_date=date(2026, 8, 20),
        )
        await progress_service.save_branch_progress(
            seeded.recall_id,
            execution_epoch=seeded.execution_epoch,
            branch_progress=MemoryBranchProgress().with_selection(
                numbering=numbering,
                final_selection=MemoryFinalSelection(
                    reason=RecallReason.SELECTED,
                    selected=(SelectedMemory(kind=SelectionKind.DAILY, id=1, reason="已选日记"),),
                ),
            ).to_branch_progress(),
            now=_NOW,
        )
        resume_gateway = _ScriptedRecallGateway()
        resume_service = _build_recall_service(
            progress_service=progress_service,
            context_service=conv_services.context,
            gateway=resume_gateway,
            snapshot_version=2,
        )
        resumed_result = await resume_service.recall(
            RecallRequest(
                conversation_id=conv_id,
                turn_id=accepted.turn_id,
                input_version=2,
                job_id="job_resume",
                retry_count=2,
            )
        )
        assert resumed_result.status is RecallStatus.READY
        assert resume_gateway.preflight_calls == 0
        assert resume_gateway.selection_inputs == []
        assert len(resume_gateway.summary_inputs) == 1

        # 3. 协程取消时立即标记进度已取消并释放快照版本引用。
        cancel_request = RecallRequest(
            conversation_id=conv_id,
            turn_id=accepted.turn_id,
            input_version=3,
            job_id="job_cancel",
            retry_count=1,
        )
        seeded_cancel = await progress_service.claim_or_resume_progress("char_01", cancel_request, now=_NOW)
        await progress_service.pin_snapshot_version(
            seeded_cancel.recall_id,
            execution_epoch=seeded_cancel.execution_epoch,
            snapshot_version=2,
            now=_NOW,
        )
        await progress_service.save_branch_progress(
            seeded_cancel.recall_id,
            execution_epoch=seeded_cancel.execution_epoch,
            branch_progress=MemoryBranchProgress().with_selection(
                numbering=numbering,
                final_selection=MemoryFinalSelection(
                    reason=RecallReason.SELECTED,
                    selected=(SelectedMemory(kind=SelectionKind.DAILY, id=1, reason="测试取消"),),
                ),
            ).to_branch_progress(),
            now=_NOW,
        )
        cancel_gateway = _ScriptedRecallGateway(summary_response=asyncio.CancelledError())
        cancel_service = _build_recall_service(
            progress_service=progress_service,
            context_service=conv_services.context,
            gateway=cancel_gateway,
            snapshot_version=2,
        )
        with pytest.raises(asyncio.CancelledError):
            await cancel_service.recall(
                RecallRequest(
                    conversation_id=conv_id,
                    turn_id=accepted.turn_id,
                    input_version=3,
                    job_id="job_cancel",
                    retry_count=2,
                )
            )
        # 快照引用必须已释放，且已取消的记录拒绝再恢复执行；
        # RecallService.recall() 应捕获领取阶段的 RecallOwnershipLostError 并安全降级为 INCOMPLETE。
        assert await progress_service.read_earliest_pinned_snapshot_version("char_01") is None
        with pytest.raises(RecallOwnershipLostError):
            await progress_service.claim_or_resume_progress("char_01", cancel_request, now=_NOW)
        cancelled_retry_result = await cancel_service.recall(
            RecallRequest(
                conversation_id=conv_id,
                turn_id=accepted.turn_id,
                input_version=3,
                job_id="job_cancel",
                retry_count=3,
            )
        )
        assert cancelled_retry_result.status is RecallStatus.INCOMPLETE


@pytest.mark.asyncio
async def test_recall_service_does_not_duplicate_summarizing_progress_save(tmp_path: Path) -> None:
    """正常选材完成后，SUMMARIZING 阶段只由 MemorySelectionService 落库一次，RecallService 不重复写入。"""
    async with open_sqlite(tmp_path / "no_dup_save.db") as db:
        await migrate_conversation(db)
        await migrate_recall(db)

        conv_services = build_conversation_services(db)
        progress_service = build_recall_progress_service(db)
        opened = await conv_services.conversations.open_conversation("char_01")
        conv_id = opened.conversation.conversation_id
        accepted = await conv_services.messages.accept_message(
            conv_id, MessageCommand(content="测试单次落库", request_id="m_nodup"),
        )

        summarizing_saves = 0
        original_save_branch = progress_service.save_branch_progress
        original_save_step = progress_service.save_recall_step

        async def spy_save_branch(*args, **kwargs):
            nonlocal summarizing_saves
            bp = kwargs.get("branch_progress")
            if bp is not None and bp.stage is RecallStage.SUMMARIZING:
                summarizing_saves += 1
            return await original_save_branch(*args, **kwargs)

        async def spy_save_step(*args, **kwargs):
            nonlocal summarizing_saves
            bp = kwargs.get("branch_progress")
            if bp is not None and bp.stage is RecallStage.SUMMARIZING:
                summarizing_saves += 1
            return await original_save_step(*args, **kwargs)

        progress_service.save_branch_progress = spy_save_branch  # type: ignore[method-assign]
        progress_service.save_recall_step = spy_save_step  # type: ignore[method-assign]

        gateway = _ScriptedRecallGateway(
            selection_steps=[
                SelectionStepResponse(
                    tool_calls=(
                        LlmToolCall(
                            id="call_fin_single",
                            name="finish_selection",
                            arguments=json.dumps({
                                "reason_code": "no_memory_needed",
                                "selected": [],
                                "unresolved": [],
                            }, ensure_ascii=False),
                        ),
                    ),
                    finish_reason="tool_calls",
                ),
            ],
        )
        recall_service = _build_recall_service(
            progress_service=progress_service,
            context_service=conv_services.context,
            gateway=gateway,
        )
        result = await recall_service.recall(
            RecallRequest(
                conversation_id=conv_id,
                turn_id=accepted.turn_id,
                input_version=1,
                job_id="job_nodup",
                retry_count=1,
            )
        )
        assert result.status is RecallStatus.EMPTY
        assert summarizing_saves == 1
