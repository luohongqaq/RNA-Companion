"""验证 10.5a 公共步骤模型与双分支强类型进度领域模型的转换与边界。"""

from datetime import date, datetime, timezone

import pytest

from features.recall.branches.memory.domain.numbering import MemoryNumbering
from features.recall.branches.memory.domain.preparation import (
    MemoryPreflightOutcome,
    QuerySource,
    RecallQueryRecord,
)
from features.recall.branches.memory.domain.progress import MemoryBranchProgress
from features.recall.branches.memory.domain.selection import MemoryFinalSelection
from features.recall.branches.memory.domain.tools import SelectedMemory, SelectionKind
from features.recall.branches.user_profile.domain.numbering import UserProfileNumbering
from features.recall.branches.user_profile.domain.progress import UserProfileBranchProgress
from features.recall.branches.user_profile.domain.selection import UserProfileFinalSelection
from features.recall.branches.user_profile.domain.tools import (
    RecallUserProfileCategory,
    SelectedUserProfile,
    UserProfileRecallTool,
)
from features.recall.domain.cursor import RecallCursorTable
from features.recall.domain.execution import (
    RecallStep,
    RecallToolExecution,
    ToolExecutionStatus,
)
from features.recall.domain.progress import RecallBranch, RecallBranchProgress, RecallStage
from features.recall.domain.selection import RecallReason, SelectionStepResponse
from shared.llm import LlmToolCall


def test_repair_preserves_submission_only_and_original_response():
    response = SelectionStepResponse(
        assistant_text="提交结果", reasoning_content="不再查阅",
        tool_calls=(LlmToolCall(id="call_1", name="finish_selection", arguments='{"selected":[]}'),),
    )
    pending = RecallStep.from_response(3, response, submission_only=True)
    execution, = pending.pending_tool_executions()
    assert execution.arguments == {"selected": []}
    repaired = pending.with_executions((
        execution.with_result(status=ToolExecutionStatus.OK, result_brief="已提交"),
    ))
    assert repaired.step_index == 3
    assert repaired.submission_only
    assert repaired.pending_tool_executions() == ()
    assert pending.pending_tool_executions() == (execution,)
    assert repaired.assistant_text == response.assistant_text
    assert repaired.reasoning_content == response.reasoning_content


def test_incomplete_profile_submission_preserves_reason():
    selection = UserProfileFinalSelection(reason=RecallReason.INCOMPLETE, unresolved=("未核实",))
    progress = UserProfileBranchProgress().with_submission(selection)
    assert progress.degraded
    assert progress.error_message == "未核实"
    assert progress.final_selection == selection


def test_recall_step_counts_submission_for_both_branches():
    memory_step = RecallStep(
        step_index=1,
        tool_executions=(
            RecallToolExecution(
                tool_call_id="call_1",
                tool_name="finish_selection",
                arguments={"reason": "selected"},
            ),
        ),
    )
    profile_step = RecallStep(
        step_index=1,
        tool_executions=(
            RecallToolExecution(
                tool_call_id="call_2",
                tool_name=UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION.value,
                arguments={"reason": "selected"},
            ),
        ),
    )

    assert memory_step.counts_as_submission() is True
    assert memory_step.counts_as_submission(UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION.value) is False
    assert profile_step.counts_as_submission(UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION.value) is True
    assert profile_step.counts_as_submission() is False


def test_memory_branch_progress_lifecycle_and_roundtrip():
    now = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
    item_id, numbering = MemoryNumbering().assign(
        kind=SelectionKind.EVENT,
        document_id="evt_1",
        revision=2,
        title="论文修改计划",
        acquire_date=date(2026, 8, 10),
    )
    cursor_id, cursor_table = RecallCursorTable().issue(
        cursor_kind="semantic_search",
        snapshot_version=5,
        query_binding={"query": "论文"},
        payload={"offset": 10},
    )
    assert cursor_id == "c1"

    preflight = MemoryPreflightOutcome(
        query_record=RecallQueryRecord(query="论文修改", source=QuerySource.MODEL),
        prefetch_page=None,
        numbering=numbering,
        cursor_table=cursor_table,
        coverage_summary={"event_count": 1},
    )

    progress = MemoryBranchProgress().with_preflight(preflight)
    assert progress.stage is RecallStage.PREFLIGHT
    assert progress.is_selected is False

    pending_step = RecallStep(
        step_index=1,
        assistant_text="继续查一下后续结果",
        tool_executions=(
            RecallToolExecution(
                tool_call_id="call_1",
                tool_name="semantic_search",
                arguments={"query": "论文修改结果"},
            ),
        ),
        created_at=now,
    )
    progress = progress.with_step(pending_step)
    assert progress.stage is RecallStage.EXPLORING
    assert len(progress.pending_tool_executions()) == 1

    done_step = RecallStep(
        step_index=1,
        assistant_text="继续查一下后续结果",
        tool_executions=(
            pending_step.tool_executions[0].with_result(
                status=ToolExecutionStatus.OK,
                result_brief="返回 1 条",
            ),
        ),
        created_at=now,
    )
    progress = progress.with_step(done_step)
    assert len(progress.steps) == 1
    assert progress.pending_tool_executions() == ()

    selection = MemoryFinalSelection(
        reason=RecallReason.SELECTED,
        selected=(SelectedMemory(kind=SelectionKind.EVENT, id=item_id, reason="匹配问题"),),
        next_turn_hint="已确认论文修改结果",
    )
    progress = progress.with_selection(final_selection=selection)
    assert progress.stage is RecallStage.SUMMARIZING
    assert progress.is_selected is True

    envelope = progress.to_branch_progress(updated_at=now)
    restored = MemoryBranchProgress.from_branch_progress(envelope)
    assert restored == progress.with_selection(final_selection=selection) or restored.to_progress_payload() == progress.to_progress_payload()
    assert restored.steps == progress.steps
    assert restored.query_record == preflight.query_record
    assert restored.numbering == numbering
    assert restored.cursor_table == cursor_table
    assert restored.final_selection == selection
    assert restored.to_selection_outcome() is not None
    assert restored.to_selection_outcome().step_count == 1

    degraded = MemoryBranchProgress().with_degraded(
        error_type="TimeoutError",
        error_message="模型调用超时",
    )
    assert degraded.degraded is True
    assert degraded.final_selection is not None
    assert degraded.final_selection.reason is RecallReason.INCOMPLETE

    with pytest.raises(ValueError):
        MemoryBranchProgress.from_branch_progress(
            RecallBranchProgress(branch=RecallBranch.USER_PROFILE, stage=RecallStage.INITIALIZING),
        )


def test_user_profile_branch_progress_lifecycle_and_roundtrip():
    now = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
    item_id, numbering = UserProfileNumbering().allocate(
        fact_id="profile_1",
        revision=1,
        category=RecallUserProfileCategory.COMMUNICATION_STYLE,
        name="喜欢先给结论再展开",
    )
    cursor_id, cursor_table = RecallCursorTable().issue(
        cursor_kind="read_user_profile_category",
        snapshot_version=5,
        query_binding={"category": "communication_style"},
        payload={"offset": 15},
    )
    assert cursor_id == "c1"

    progress = UserProfileBranchProgress().with_preflight(numbering, cursor_table=cursor_table)
    assert progress.stage is RecallStage.PREFLIGHT
    assert progress.is_selected is False

    step = RecallStep(
        step_index=1,
        tool_executions=(
            RecallToolExecution(
                tool_call_id="call_p1",
                tool_name=UserProfileRecallTool.READ_USER_PROFILE_CATEGORY.value,
                arguments={"category": "communication_style"},
                status=ToolExecutionStatus.OK,
                result_brief="返回 1 条画像",
            ),
        ),
        created_at=now,
    )
    progress = progress.with_step(step)
    assert progress.stage is RecallStage.EXPLORING
    assert len(progress.steps) == 1

    selection = UserProfileFinalSelection(
        reason=RecallReason.SELECTED,
        selected=(SelectedUserProfile(id=item_id, reason="影响回复表达风格"),),
    )
    progress = progress.with_selection(final_selection=selection)
    assert progress.stage is RecallStage.SUMMARIZING
    assert progress.is_selected is True

    envelope = progress.to_branch_progress(updated_at=now)
    restored = UserProfileBranchProgress.from_branch_progress(envelope)
    assert restored.to_progress_payload() == progress.to_progress_payload()
    assert restored.steps == progress.steps
    assert restored.numbering == numbering
    assert restored.cursor_table == cursor_table
    assert restored.final_selection == selection
    assert restored.to_selection_outcome() is not None
    assert restored.to_selection_outcome().selected_fact_refs() == (("profile_1", 1),)

    degraded = UserProfileBranchProgress().with_degraded(
        error_type="TimeoutError",
        error_message="画像模型超时",
    )
    assert degraded.degraded is True
    assert degraded.final_selection is not None
    assert degraded.final_selection.reason is RecallReason.INCOMPLETE

    with pytest.raises(ValueError):
        UserProfileBranchProgress.from_branch_progress(
            RecallBranchProgress(branch=RecallBranch.MEMORY, stage=RecallStage.INITIALIZING),
        )
