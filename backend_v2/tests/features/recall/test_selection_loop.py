"""验证 09.6 多步探索、搜索超时、独立限时交卷与崩溃重放。"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from contracts.memory import (
    EventCardEntryView,
    EventCardMemoryContent,
    EventCardMemoryDetail,
    EventCardMemorySearchPage,
    MemorySnapshotCoverage,
    TopicDayBlockSearchPage,
)
from contracts.recall import RecallRequest
from features.recall import RecallConfig, build_recall_progress_service, migrate as migrate_recall
from features.recall.branches.memory.domain.preparation import (
    MemoryPreflightOutcome,
    MemorySelectionInput,
    QuerySource,
    RecallQueryRecord,
)
from features.recall.domain.context import RecallExecutionContext
from features.recall.domain.cursor import RecallCursorTable
from features.recall.selection.tool_runner import run_selection_tool
from features.recall.branches.memory.domain.execution import RecallStep, RecallToolExecution, ToolExecutionStatus
from features.recall.branches.memory.domain.numbering import MemoryNumbering
from features.recall.branches.memory.domain.progress import MemoryBranchProgress
from features.recall.domain.progress import RecallBranch, RecallStage
from features.recall.domain.selection import RecallReason, SelectionStepInput, SelectionStepResponse
from features.recall.branches.memory.domain.tools import SelectionKind
from features.recall.branches.memory.material_reader import RecallMaterialReader
from features.recall.branches.memory.selection_service import MemorySelectionService
from features.recall.branches.memory.tools.executor import MemoryToolExecutor
from features.recall.branches.memory.tools.expand_handler import ExpandToolHandler
from features.recall.branches.memory.tools.finish_handler import FinishSelectionToolHandler
from features.recall.branches.memory.tools.keyword_search_handler import KeywordSearchToolHandler
from features.recall.branches.memory.tools.list_handler import ListToolHandler
from features.recall.branches.memory.tools.semantic_search_handler import SemanticSearchToolHandler
from infrastructure.sqlite import open_sqlite
from shared.llm import LlmToolCall


_BASE_TIME = datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc)


class _CharCounter:
    def count(self, text: str) -> int:
        return len(text)

    def find_prefix_end(self, text: str, max_tokens: int) -> int:
        return min(len(text), max(0, max_tokens))


def _make_selection_input(
    *,
    numbering: MemoryNumbering | None = None,
    cursor_table: RecallCursorTable | None = None,
) -> MemorySelectionInput:
    return MemorySelectionInput(
        system_prompt="你是记忆选材助手。",
        initial_payload={"CURRENT_INPUT": "那次麦克风复测怎么样了？"},
        preflight=MemoryPreflightOutcome(
            query_record=RecallQueryRecord(query=None, source=QuerySource.MODEL),
            prefetch_page=None,
            numbering=numbering or MemoryNumbering(),
            cursor_table=cursor_table or RecallCursorTable(),
            coverage_summary=MemorySnapshotCoverage(
                character_id="char_1", snapshot_version=3, event_count=1,
            ).to_prompt_dict(),
        ),
        anchored_at=_BASE_TIME,
    )


def _make_executor() -> MemoryToolExecutor:
    counter = _CharCounter()
    event_detail = EventCardMemoryDetail(
        document_id="ev_mic",
        character_id="char_1",
        title="复测收音",
        acquire_date=date(2026, 8, 23),
        revision=1,
        updated_at=_BASE_TIME,
        document=EventCardMemoryContent(
            name="复测收音",
            acquire_date=date(2026, 8, 23),
            entries=(EventCardEntryView(
                entry_id="ev_mic-1", kind="event", actor="user",
                statement="切换输入设备后外接麦克风复测成功", acquire_time=date(2026, 8, 23),
            ),),
        ),
    )
    material_reader = RecallMaterialReader(AsyncMock(), AsyncMock(), counter)
    semantic_handler = SemanticSearchToolHandler(
        search_memories=AsyncMock(return_value=()),
        material_reader=material_reader,
        counter=counter,
    )
    return MemoryToolExecutor(
        semantic_search_handler=semantic_handler,
        keyword_search_handler=KeywordSearchToolHandler(
            search_dailies=AsyncMock(),
            search_event_cards=AsyncMock(return_value=EventCardMemorySearchPage(
                items=(event_detail,), next_cursor=None,
            )),
            search_topic_day_blocks=AsyncMock(return_value=TopicDayBlockSearchPage(items=(), next_cursor=None)),
            counter=counter,
        ),
        list_handler=ListToolHandler(
            list_daily_details=AsyncMock(), list_event_cards=AsyncMock(),
            list_topic_overviews=AsyncMock(), counter=counter,
        ),
        expand_handler=ExpandToolHandler(
            read_daily=AsyncMock(), read_daily_by_date=AsyncMock(),
            read_event_card=AsyncMock(), read_topic_timeline=AsyncMock(), counter=counter,
        ),
        finish_handler=FinishSelectionToolHandler(),
    )


def _ctx_and_branch(progress):
    assert progress.snapshot_version is not None
    context = RecallExecutionContext(
        recall_id=progress.recall_id,
        execution_epoch=progress.execution_epoch,
        character_id=progress.character_id,
        conversation_id=progress.conversation_id,
        turn_id=progress.turn_id,
        input_version=progress.input_version,
        snapshot_version=progress.snapshot_version,
        search_deadline_at=progress.search_deadline_at,
        character_background={"name": "小雨"},
        user_appellation="对方",
    )
    branch = MemoryBranchProgress.from_branch_progress(progress.branch_progress(RecallBranch.MEMORY))
    return context, branch


@pytest.mark.asyncio
async def test_tool_exception_records_location_without_arguments(caplog):
    """在执行工具的边界记录异常位置，保留异常供分支降级。"""
    async def fail_lookup():
        raise RuntimeError("private-query")

    with pytest.raises(RuntimeError):
        await run_selection_tool(fail_lookup, tool_name="expand", remaining_seconds=1)
    assert "recall.tool_failed tool=expand error_type=RuntimeError" in caplog.text
    assert "location=test_selection_loop.py:fail_lookup:" in caplog.text
    assert "private-query" not in caplog.text


@pytest.mark.asyncio
async def test_tool_downstream_timeout_is_not_budget_exhaustion(caplog):
    """工具自身超时要交给原分支处理，不能当成搜索时间耗尽。"""
    execute = AsyncMock(side_effect=TimeoutError("private-request"))
    with pytest.raises(TimeoutError):
        await run_selection_tool(execute, tool_name="list", remaining_seconds=10)
    assert "tool=list source=downstream" in caplog.text
    assert "private-request" not in caplog.text
    assert await run_selection_tool(execute, tool_name="list", remaining_seconds=0) is None
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_expiry_during_tool_skips_rest_and_keeps_call_ids(caplog):
    """首个工具运行中耗尽预算时，同一步剩余查询也要收到对应错误。"""
    context = RecallExecutionContext(
        recall_id="slow-tools", execution_epoch=1, character_id="char", conversation_id="conv",
        turn_id="turn", input_version=1, snapshot_version=1,
        search_deadline_at=_BASE_TIME + timedelta(milliseconds=50),
        character_background={}, user_appellation="主人",
    )
    executor = AsyncMock()

    async def stall(*args, **kwargs):
        await asyncio.sleep(60)

    executor.execute.side_effect = stall
    service = MemorySelectionService(writer=AsyncMock(), tool_executor=executor, progress_service=AsyncMock())
    messages = []
    async with asyncio.timeout(1):
        result = await service._execute_step_tools(
            context=context, tool_calls=tuple(
                LlmToolCall(id=name, name="semantic_search", arguments="{}") for name in ("one", "two")
            ),
            messages=messages, numbering=MemoryNumbering(), cursor_table=RecallCursorTable(),
            clock=lambda: _BASE_TIME,
        )
    executor.execute.assert_awaited_once()
    assert "tool=semantic_search source=search_deadline" in caplog.text
    assert result.cutoff_during_tools
    assert [message.tool_call_id for message in messages] == ["one", "two"]
    assert all(item.status is ToolExecutionStatus.ERROR for item in result.executions)


@pytest.mark.asyncio
async def test_exploration_loop_preserves_reasoning_and_persists_selection(tmp_path) -> None:
    async with open_sqlite(tmp_path / "loop.db") as database:
        await migrate_recall(database)
        progress_service = build_recall_progress_service(database)
        progress = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_1", 1, "job_1", 0), now=_BASE_TIME,
        )
        await progress_service.pin_snapshot_version(
            progress.recall_id, execution_epoch=1, snapshot_version=3, now=_BASE_TIME,
        )
        progress = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_1", 1, "job_1", 0), now=_BASE_TIME,
        )

        recorded_inputs: list[SelectionStepInput] = []

        async def fake_step(step_input: SelectionStepInput) -> SelectionStepResponse:
            recorded_inputs.append(step_input)
            if len(recorded_inputs) == 1:
                return SelectionStepResponse(
                    assistant_text="",
                    reasoning_content="先用关键词搜一下麦克风复测。",
                    tool_calls=(LlmToolCall(
                        id="call_1",
                        name="keyword_search",
                        arguments=json.dumps({
                            "literal_terms": ["麦克风"],
                            "kinds": ["event"],
                            "reason": "查麦克风复测事件",
                        }, ensure_ascii=False),
                    ),),
                    finish_reason="tool_calls",
                )
            return SelectionStepResponse(
                assistant_text="",
                reasoning_content="已经拿到 #1，直接交卷。",
                tool_calls=(LlmToolCall(
                    id="call_2",
                    name="finish_selection",
                    arguments=json.dumps({
                        "reason_code": "selected",
                        "selected": [{"kind": "event", "id": 1, "reason": "记录了切换设备后复测成功"}],
                        "unresolved": [],
                        "next_turn_hint": "已核对复测收音事件卡。",
                    }, ensure_ascii=False),
                ),),
                finish_reason="tool_calls",
            )

        gateway = AsyncMock()
        gateway.request_selection_step.side_effect = fake_step
        selection_service = MemorySelectionService(
            writer=gateway,
            tool_executor=_make_executor(),
            progress_service=progress_service,
        )

        outcome = await selection_service.select_memories(
            *_ctx_and_branch(progress), _make_selection_input(), clock=lambda: _BASE_TIME + timedelta(seconds=1),
        )

        # 1. 第 2 轮请求必须原样回传第 1 轮的 reasoning_content 与 tool 结果。
        assert len(recorded_inputs) == 2
        assistant_msg = next(msg for msg in recorded_inputs[1].messages if msg.role == "assistant")
        assert assistant_msg.reasoning_content == "先用关键词搜一下麦克风复测。"
        assert any(msg.role == "tool" and msg.tool_call_id == "call_1" for msg in recorded_inputs[1].messages)

        # 2. 终选成功、阶段推进到 SUMMARIZING、步骤表已完整落库。
        assert outcome.final_selection.reason is RecallReason.SELECTED
        assert outcome.final_selection.selected[0].kind is SelectionKind.EVENT
        assert outcome.final_selection.next_turn_hint == "已核对复测收音事件卡。"

        reloaded = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_1", 1, "job_1", 1), now=_BASE_TIME + timedelta(seconds=2),
        )
        reloaded_memory = MemoryBranchProgress.from_branch_progress(
            reloaded.branch_progress(RecallBranch.MEMORY),
        )
        assert reloaded_memory.stage is RecallStage.SUMMARIZING
        assert reloaded_memory.final_selection == outcome.final_selection
        assert len(reloaded_memory.steps) == 2
        assert reloaded_memory.steps[0].tool_executions[0].status is ToolExecutionStatus.OK


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [False, True])
async def test_search_timeout_triggers_forced_submission_with_one_retry(tmp_path, mixed) -> None:
    async with open_sqlite(tmp_path / "timeout.db") as database:
        await migrate_recall(database)
        config = RecallConfig(search_timeout_seconds=15.0, max_submission_retries=1)
        progress_service = build_recall_progress_service(database, config=config)
        progress = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_2", 1, "job_2", 0), now=_BASE_TIME,
        )
        await progress_service.pin_snapshot_version(
            progress.recall_id, execution_epoch=1, snapshot_version=3, now=_BASE_TIME,
        )
        progress = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_2", 1, "job_2", 0), now=_BASE_TIME,
        )

        calls: list[SelectionStepInput] = []

        async def fake_step(step_input: SelectionStepInput) -> SelectionStepResponse:
            calls.append(step_input)
            if len(calls) == 1:
                # 探索超时后，交卷有独立的超时上限。
                raise asyncio.TimeoutError()
            if len(calls) == 2:
                if mixed:
                    return SelectionStepResponse(tool_calls=(
                        LlmToolCall(id="first", name="finish_selection", arguments="{}"),
                        LlmToolCall(id="second", name="search", arguments="{}"),
                    ))
                # 第 1 次强制交卷故意填错编号 #999，触发 1 次纠错重试。
                return SelectionStepResponse(
                    tool_calls=(LlmToolCall(
                        id="f_bad",
                        name="finish_selection",
                        arguments=json.dumps({
                            "reason_code": "selected",
                            "selected": [{"kind": "event", "id": 999, "reason": "错误编号"}],
                            "unresolved": [],
                        }, ensure_ascii=False),
                    ),),
                )
            if mixed and len(calls) == 3:
                raise asyncio.CancelledError
            # 第 2 次（重试）修正为合法 incomplete 交卷。
            return SelectionStepResponse(
                tool_calls=(LlmToolCall(
                    id="f_ok",
                    name="finish_selection",
                    arguments=json.dumps({
                        "reason_code": "incomplete",
                        "selected": [],
                        "unresolved": ["搜索超时未完成检索"],
                        "next_turn_hint": "下轮可直接用关键词搜麦克风。",
                    }, ensure_ascii=False),
                ),),
            )

        gateway = AsyncMock()
        gateway.request_selection_step.side_effect = fake_step
        selection_service = MemorySelectionService(
            writer=gateway,
            tool_executor=_make_executor(),
            progress_service=progress_service,
            config=config,
        )

        if mixed:
            with pytest.raises(asyncio.CancelledError):
                await selection_service.select_memories(*_ctx_and_branch(progress), _make_selection_input(), clock=lambda: _BASE_TIME)
            progress = await progress_service.claim_or_resume_progress(
                "char_1", RecallRequest("conv_1", "turn_2", 1, "job_2", 0), now=_BASE_TIME,
            )
            mem_after_cancel = MemoryBranchProgress.from_branch_progress(
                progress.branch_progress(RecallBranch.MEMORY),
            )
            assert mem_after_cancel.steps[-1].submission_only
        outcome = await selection_service.select_memories(
            *_ctx_and_branch(progress), _make_selection_input(), clock=lambda: _BASE_TIME + timedelta(seconds=2),
        )
        assert len(calls) == (4 if mixed else 3)
        assert calls[-1].tools == calls[1].tools
        # 强制交卷阶段只暴露 finish_selection，并使用 60 秒防挂死安全超时上限。
        assert calls[1].timeout_seconds == config.forced_submission_timeout_seconds
        assert len(calls[1].tools) == 1
        assert calls[1].tools[0]["function"]["name"] == "finish_selection"
        assert calls[2].timeout_seconds == config.forced_submission_timeout_seconds
        if mixed:
            assert [m.tool_call_id for m in calls[2].messages if m.role == "tool"] == ["first", "second"]
        assert outcome.final_selection.reason is RecallReason.INCOMPLETE
        assert outcome.final_selection.next_turn_hint == "下轮可直接用关键词搜麦克风。"


@pytest.mark.asyncio
async def test_crash_recovery_replays_pending_tool_step_and_continues(tmp_path) -> None:
    async with open_sqlite(tmp_path / "recover.db") as database:
        await migrate_recall(database)
        progress_service = build_recall_progress_service(database)
        progress = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_3", 1, "job_3", 0), now=_BASE_TIME,
        )
        await progress_service.pin_snapshot_version(
            progress.recall_id, execution_epoch=1, snapshot_version=3, now=_BASE_TIME,
        )
        # 模拟第 1 步模型提出 keyword_search 后尚未执行完（status=None）就进程崩溃。
        await progress_service.save_recall_step(
            progress.recall_id,
            execution_epoch=1,
            step=RecallStep(
                step_index=1,
                reasoning_content="先查麦克风",
                tool_executions=(RecallToolExecution(
                    tool_call_id="call_pending",
                    tool_name="keyword_search",
                    arguments={"literal_terms": ["麦克风"], "kinds": ["event"], "reason": "查麦克风"},
                ),),
            ),
            now=_BASE_TIME + timedelta(seconds=1),
        )

        # 新执行者换手恢复（epoch=2），应自动补跑 call_pending 并把结果交给模型继续交卷。
        resumed = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_3", 1, "job_3", 1), now=_BASE_TIME + timedelta(seconds=2),
        )
        resumed_memory = MemoryBranchProgress.from_branch_progress(
            resumed.branch_progress(RecallBranch.MEMORY),
        )
        assert len(resumed_memory.pending_tool_executions()) == 1

        gateway = AsyncMock()
        gateway.request_selection_step.return_value = SelectionStepResponse(
            tool_calls=(LlmToolCall(
                id="call_finish",
                name="finish_selection",
                arguments=json.dumps({
                    "reason_code": "selected",
                    "selected": [{"kind": "event", "id": 1, "reason": "恢复重放后拿到 #1"}],
                    "unresolved": [],
                }, ensure_ascii=False),
            ),),
        )
        selection_service = MemorySelectionService(
            writer=gateway,
            tool_executor=_make_executor(),
            progress_service=progress_service,
        )

        outcome = await selection_service.select_memories(
            *_ctx_and_branch(resumed), _make_selection_input(), clock=lambda: _BASE_TIME + timedelta(seconds=3),
        )
        assert outcome.final_selection.reason is RecallReason.SELECTED
        assert outcome.numbering.resolve(1) is not None
        assert outcome.numbering.resolve(1).document_id == "ev_mic"

        # 验证崩溃前的第 1 步已在数据库中补齐状态为 OK。
        after = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_3", 1, "job_3", 2), now=_BASE_TIME + timedelta(seconds=4),
        )
        after_memory = MemoryBranchProgress.from_branch_progress(
            after.branch_progress(RecallBranch.MEMORY),
        )
        assert after_memory.steps[0].tool_executions[0].status is ToolExecutionStatus.OK


@pytest.mark.asyncio
async def test_cancellation_propagates_immediately(tmp_path) -> None:
    async with open_sqlite(tmp_path / "cancel.db") as database:
        await migrate_recall(database)
        progress_service = build_recall_progress_service(database)
        progress = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_4", 1, "job_4", 0), now=_BASE_TIME,
        )
        await progress_service.pin_snapshot_version(
            progress.recall_id, execution_epoch=1, snapshot_version=3, now=_BASE_TIME,
        )
        progress = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_4", 1, "job_4", 0), now=_BASE_TIME,
        )

        gateway = AsyncMock()
        gateway.request_selection_step.side_effect = asyncio.CancelledError()
        selection_service = MemorySelectionService(
            writer=gateway,
            tool_executor=_make_executor(),
            progress_service=progress_service,
        )

        with pytest.raises(asyncio.CancelledError):
            await selection_service.select_memories(
                *_ctx_and_branch(progress), _make_selection_input(), clock=lambda: _BASE_TIME + timedelta(seconds=1),
            )


@pytest.mark.asyncio
async def test_resume_exhausted_forced_submission_does_not_call_writer(tmp_path) -> None:
    """交卷两次都只返回正文后崩溃，恢复时不能重新获得两次调用。"""
    async with open_sqlite(tmp_path / "exhausted.db") as database:
        await migrate_recall(database)
        service = build_recall_progress_service(database)
        request = RecallRequest("conv_1", "turn_6", 1, "job_6", 0)
        progress = await service.claim_or_resume_progress("char_1", request, now=_BASE_TIME)
        await service.pin_snapshot_version(
            progress.recall_id, execution_epoch=1, snapshot_version=3, now=_BASE_TIME,
        )
        for index in (1, 2):
            await service.save_recall_step(
                progress.recall_id, execution_epoch=1, now=_BASE_TIME,
                step=RecallStep(step_index=index, assistant_text="未调用工具", submission_only=True),
            )
        resumed = await service.claim_or_resume_progress("char_1", request, now=_BASE_TIME)
        writer = AsyncMock()
        selection = MemorySelectionService(
            writer=writer, tool_executor=_make_executor(), progress_service=service,
            config=RecallConfig(max_submission_retries=1),
        )
        result = await selection.select_memories(*_ctx_and_branch(resumed), _make_selection_input(), clock=lambda: _BASE_TIME)
        writer.request_selection_step.assert_not_awaited()
        assert result.final_selection.reason is RecallReason.INCOMPLETE


@pytest.mark.asyncio
async def test_crash_recovery_preserves_rejected_mixed_batch_and_error_executions(tmp_path) -> None:
    """恢复重放时不得重新执行历史上已拒绝的混合交卷或超时截断 ERROR 调用。"""
    async with open_sqlite(tmp_path / "recover_errors.db") as database:
        await migrate_recall(database)
        progress_service = build_recall_progress_service(database)
        progress = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_5", 1, "job_5", 0), now=_BASE_TIME,
        )
        await progress_service.pin_snapshot_version(
            progress.recall_id, execution_epoch=1, snapshot_version=3, now=_BASE_TIME,
        )

        # 第 1 步：原先已被明确拒绝的混合批次（keyword_search + finish_selection 均为 ERROR）。
        await progress_service.save_recall_step(
            progress.recall_id,
            execution_epoch=1,
            step=RecallStep(
                step_index=1,
                tool_executions=(
                    RecallToolExecution(
                        tool_call_id="mix_search",
                        tool_name="keyword_search",
                        arguments={"literal_terms": ["麦克风"], "kinds": ["event"], "reason": "混批查询"},
                        status=ToolExecutionStatus.ERROR,
                        result_brief="finish_selection 必须单独调用，不能与其他检索工具混在同一批请求中。",
                    ),
                    RecallToolExecution(
                        tool_call_id="mix_finish",
                        tool_name="finish_selection",
                        arguments={"reason_code": "no_memory_needed", "selected": [], "unresolved": []},
                        status=ToolExecutionStatus.ERROR,
                        result_brief="finish_selection 必须单独调用，不能与其他检索工具混在同一批请求中。",
                    ),
                ),
            ),
            now=_BASE_TIME + timedelta(seconds=1),
        )
        # 第 2 步：原先因时间耗尽被跳过的调用（ERROR）+ 另一次已崩溃未执行的混合批次（PENDING）。
        await progress_service.save_recall_step(
            progress.recall_id,
            execution_epoch=1,
            step=RecallStep(
                step_index=2,
                tool_executions=(
                    RecallToolExecution(
                        tool_call_id="timeout_skip",
                        tool_name="keyword_search",
                        arguments={"literal_terms": ["麦克风"], "kinds": ["event"], "reason": "超时跳过"},
                        status=ToolExecutionStatus.ERROR,
                        result_brief="搜索时间已耗尽，本次查询已截断，请立即调用 finish_selection 提交已有材料。",
                    ),
                ),
            ),
            now=_BASE_TIME + timedelta(seconds=2),
        )
        await progress_service.save_recall_step(
            progress.recall_id,
            execution_epoch=1,
            step=RecallStep(
                step_index=3,
                tool_executions=(
                    RecallToolExecution(
                        tool_call_id="pending_mix_1",
                        tool_name="keyword_search",
                        arguments={"literal_terms": ["麦克风"], "kinds": ["event"], "reason": "崩溃混批"},
                    ),
                    RecallToolExecution(
                        tool_call_id="pending_mix_2",
                        tool_name="finish_selection",
                        arguments={"reason_code": "no_memory_needed", "selected": [], "unresolved": []},
                    ),
                ),
            ),
            now=_BASE_TIME + timedelta(seconds=3),
        )

        resumed = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_5", 1, "job_5", 1), now=_BASE_TIME + timedelta(seconds=4),
        )

        # 用 spy 包装 tool_executor，验证恢复阶段不会重跑任何已拒绝或混批工具。
        real_executor = _make_executor()
        executed_call_ids: list[str] = []
        original_execute = real_executor.execute

        async def spy_execute(context, *, tool_call_id, tool_name, raw_arguments):
            executed_call_ids.append(tool_call_id)
            return await original_execute(
                context, tool_call_id=tool_call_id, tool_name=tool_name, raw_arguments=raw_arguments,
            )

        real_executor.execute = spy_execute  # type: ignore[method-assign]

        gateway = AsyncMock()
        gateway.request_selection_step.return_value = SelectionStepResponse(
            tool_calls=(LlmToolCall(
                id="final_ok",
                name="finish_selection",
                arguments=json.dumps({
                    "reason_code": "no_relevant_memory",
                    "selected": [],
                    "unresolved": [],
                }, ensure_ascii=False),
            ),),
        )
        selection_service = MemorySelectionService(
            writer=gateway,
            tool_executor=real_executor,
            progress_service=progress_service,
        )

        outcome = await selection_service.select_memories(
            *_ctx_and_branch(resumed), _make_selection_input(), clock=lambda: _BASE_TIME + timedelta(seconds=5),
        )
        # 绝不能误接受 mix_finish 或 pending_mix_2，最终应走到模型第 4 步的 final_ok。
        assert outcome.final_selection.reason is RecallReason.NO_RELEVANT_MEMORY
        assert executed_call_ids == ["final_ok"]
        # 原本 PENDING 的第 3 步混批应被补标记为 ERROR 并落库。
        after = await progress_service.claim_or_resume_progress(
            "char_1", RecallRequest("conv_1", "turn_5", 1, "job_5", 2), now=_BASE_TIME + timedelta(seconds=6),
        )
        after_memory = MemoryBranchProgress.from_branch_progress(
            after.branch_progress(RecallBranch.MEMORY),
        )
        assert all(exec_item.status is ToolExecutionStatus.ERROR for exec_item in after_memory.steps[2].tool_executions)
