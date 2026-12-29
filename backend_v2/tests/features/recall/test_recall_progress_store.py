from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from contracts.recall import RecallRequest, RecallStatus
from features.memory import build_memory_snapshot_service, migrate as migrate_memory
from features.memory.store.orm_models import MemorySnapshotRow, MemorySnapshotVersionRow
from features.recall import RecallConfig, build_recall_progress_service, migrate as migrate_recall
from features.recall.branches.memory.domain.execution import RecallStep, RecallToolExecution, ToolExecutionStatus
from features.recall.branches.memory.domain.numbering import MemoryNumbering, NumberedRecallItem
from features.recall.branches.memory.domain.preparation import (
    MemoryPreflightOutcome,
    QuerySource,
    RecallQueryRecord,
)
from features.recall.branches.memory.domain.progress import MemoryBranchProgress
from features.recall.branches.memory.domain.search import RecallToolCacheRecord
from features.recall.branches.memory.domain.selection import MemoryFinalSelection
from features.recall.domain.cursor import RecallCursorTable
from features.recall.domain.selection import RecallReason
from features.recall.domain.progress import (
    RecallBranch,
    RecallOwnershipLostError,
    RecallRunStatus,
    RecallStage,
)
from features.recall.branches.memory.domain.tools import SelectedMemory, SelectionKind
from infrastructure.sqlite import open_sqlite


_BASE_TIME = datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc)


def _make_request(
    *,
    conversation_id: str = "conv_1",
    turn_id: str = "turn_1",
    input_version: int = 1,
    job_id: str = "job_1",
    retry_count: int = 0,
) -> RecallRequest:
    return RecallRequest(
        conversation_id=conversation_id,
        turn_id=turn_id,
        input_version=input_version,
        job_id=job_id,
        retry_count=retry_count,
    )


@pytest.mark.asyncio
async def test_claim_resume_steps_and_epoch_fencing(tmp_path: Path) -> None:
    async with open_sqlite(tmp_path / "recall.db") as database:
        await migrate_recall(database)
        service = build_recall_progress_service(
            database, config=RecallConfig(search_timeout_seconds=15.0),
        )

        # 1. 首次创建：处于 initializing，snapshot_version 为 None，触发快照保护返回 0。
        progress = await service.claim_or_resume_progress(
            "char_1", _make_request(), now=_BASE_TIME,
        )
        assert progress.execution_epoch == 1
        assert progress.run_status is RecallRunStatus.RUNNING
        assert progress.stage is RecallStage.INITIALIZING
        assert progress.snapshot_version is None
        assert progress.remaining_search_seconds(now=_BASE_TIME + timedelta(seconds=5)) == 10.0
        assert await service.read_earliest_pinned_snapshot_version("char_1") == 0

        # 2. 固定快照版本为 7 后，最早活跃版本精确返回 7。
        await service.pin_snapshot_version(
            progress.recall_id,
            execution_epoch=1,
            snapshot_version=7,
            now=_BASE_TIME + timedelta(seconds=1),
        )
        assert await service.read_earliest_pinned_snapshot_version("char_1") == 7

        # 3. 保存预检索查询词与临时编号表。
        entry = NumberedRecallItem(
            item_id=1,
            kind=SelectionKind.TOPIC_DAY,
            document_id="topic_intern",
            revision=2,
            title="暑期实习",
            acquire_date=date(2026, 8, 25),
        )
        memory_progress = MemoryBranchProgress().with_preflight(
            MemoryPreflightOutcome(
                query_record=RecallQueryRecord(query="暑期实习 个人网站", source=QuerySource.MODEL),
                prefetch_page=None,
                numbering=MemoryNumbering(items=(entry,)),
                cursor_table=RecallCursorTable(),
                coverage_summary={},
            )
        )
        await service.save_branch_progress(
            progress.recall_id,
            execution_epoch=1,
            branch_progress=memory_progress.to_branch_progress(),
            now=_BASE_TIME + timedelta(seconds=2),
        )

        # 4. 模型提出工具调用后先落库（status 为 None），尚未执行完就崩溃。
        pending_step = RecallStep(
            step_index=1,
            assistant_text="先查实习相关主题",
            reasoning_content="需要核对实习时间线",
            tool_executions=(
                RecallToolExecution(
                    tool_call_id="call_1",
                    tool_name="search",
                    arguments={"query": "实习", "kinds": ["topic"]},
                ),
            ),
        )
        memory_progress = memory_progress.with_step(pending_step)
        await service.save_recall_step(
            progress.recall_id,
            execution_epoch=1,
            branch=RecallBranch.MEMORY,
            step=pending_step,
            branch_progress=memory_progress.to_branch_progress(),
            now=_BASE_TIME + timedelta(seconds=3),
        )

        # 5. 模拟崩溃换手重领：保留原 deadline、snapshot_version 与未完成工具调用，epoch 推进到 2。
        resumed = await service.claim_or_resume_progress(
            "char_1",
            _make_request(job_id="job_1", retry_count=1),
            now=_BASE_TIME + timedelta(seconds=6),
        )
        assert resumed.recall_id == progress.recall_id
        assert resumed.execution_epoch == 2
        assert resumed.snapshot_version == 7
        assert resumed.search_deadline_at == progress.search_deadline_at
        resumed_memory = MemoryBranchProgress.from_branch_progress(
            resumed.branch_progress(RecallBranch.MEMORY),
        )
        assert resumed_memory.query_record == RecallQueryRecord(
            query="暑期实习 个人网站", source=QuerySource.MODEL,
        )
        assert resumed_memory.numbering.resolve(1) == entry
        assert [item.tool_call_id for item in resumed_memory.pending_tool_executions()] == ["call_1"]

        # 6. 旧执行者（epoch=1）与旧重试号（retry_count=0）均被拒绝。
        with pytest.raises(RecallOwnershipLostError):
            await service.save_branch_progress(
                progress.recall_id,
                execution_epoch=1,
                branch_progress=memory_progress.to_branch_progress(),
                now=_BASE_TIME + timedelta(seconds=7),
            )
        with pytest.raises(RecallOwnershipLostError):
            await service.claim_or_resume_progress(
                "char_1",
                _make_request(job_id="job_1", retry_count=0),
                now=_BASE_TIME + timedelta(seconds=7),
            )

        # 7. 新执行者（epoch=2）补齐工具轻量结果并提交最终选材与总结。
        completed_step = RecallStep(
            step_index=1,
            assistant_text="先查实习相关主题",
            reasoning_content="需要核对实习时间线",
            tool_executions=(
                pending_step.tool_executions[0].with_result(
                    status=ToolExecutionStatus.OK,
                    result_brief="命中 3 份主题日块（#1-#3）",
                ),
            ),
        )
        final_selection = MemoryFinalSelection(
            reason=RecallReason.SELECTED,
            selected=(
                SelectedMemory(
                    kind=SelectionKind.TOPIC_DAY,
                    id=1,
                    reason="记录了暑期实习时间线",
                ),
            ),
            next_turn_hint="已确认实习主题为 #1，若下轮继续追问可展开其后续阶段。",
        )
        done_memory = resumed_memory.with_step(completed_step).with_selection(
            final_selection=final_selection,
        )
        await service.save_recall_step(
            resumed.recall_id,
            execution_epoch=2,
            branch=RecallBranch.MEMORY,
            step=completed_step,
            branch_progress=done_memory.to_branch_progress(),
            now=_BASE_TIME + timedelta(seconds=8),
        )

        result = await service.complete_recall_progress(
            resumed.recall_id,
            execution_epoch=2,
            result_status=RecallStatus.READY,
            reason=RecallReason.SELECTED,
            summary_text="用户 8 月下旬确定了暑期实习安排。",
            now=_BASE_TIME + timedelta(seconds=10),
        )
        assert result.status is RecallStatus.READY
        assert result.summary == "用户 8 月下旬确定了暑期实习安排。"

        # 完成后释放快照版本引用，且按回合回取无需 recall_id。
        assert await service.read_earliest_pinned_snapshot_version("char_1") is None
        loaded = await service.read_recall_result("conv_1", "turn_1", 1)
        assert loaded == result

        again = await service.claim_or_resume_progress(
            "char_1", _make_request(job_id="job_2", retry_count=0), now=_BASE_TIME + timedelta(seconds=12),
        )
        again_memory = MemoryBranchProgress.from_branch_progress(
            again.branch_progress(RecallBranch.MEMORY),
        )
        assert again.run_status is RecallRunStatus.COMPLETED
        assert again_memory.stage is RecallStage.SUMMARIZING
        assert again.execution_epoch == 2
        assert again_memory.final_selection == final_selection
        assert again.to_result() == result
        assert again_memory.pending_tool_executions() == ()


@pytest.mark.asyncio
async def test_recent_turn_histories_with_next_turn_hint(tmp_path: Path) -> None:
    async with open_sqlite(tmp_path / "histories.db") as database:
        await migrate_recall(database)
        service = build_recall_progress_service(database)

        # turn_1 有两个输入版本：v1 被取消，v2 正常完成（无需记忆注入）；turn_2 超时未完成但带下轮经验提示。
        p1_v1 = await service.claim_or_resume_progress(
            "char_1", _make_request(turn_id="turn_1", input_version=1), now=_BASE_TIME,
        )
        cancelled = await service.cancel_recall_progress(
            p1_v1.recall_id,
            execution_epoch=1,
            reason="superseded_by_new_input",
            now=_BASE_TIME + timedelta(seconds=1),
        )
        assert cancelled is True

        # 已取消记录不能再恢复执行。
        with pytest.raises(RecallOwnershipLostError):
            await service.claim_or_resume_progress(
                "char_1",
                _make_request(turn_id="turn_1", input_version=1, retry_count=1),
                now=_BASE_TIME + timedelta(seconds=2),
            )

        p1_v2 = await service.claim_or_resume_progress(
            "char_1", _make_request(turn_id="turn_1", input_version=2), now=_BASE_TIME + timedelta(seconds=2),
        )
        await service.save_branch_progress(
            p1_v2.recall_id,
            execution_epoch=1,
            branch_progress=MemoryBranchProgress().with_selection(
                final_selection=MemoryFinalSelection(
                    reason=RecallReason.NO_MEMORY_NEEDED,
                    next_turn_hint="本轮只是闲聊问候，无需调记忆。",
                ),
            ).to_branch_progress(),
            now=_BASE_TIME + timedelta(seconds=3),
        )
        await service.complete_recall_progress(
            p1_v2.recall_id,
            execution_epoch=1,
            result_status=RecallStatus.EMPTY,
            reason=RecallReason.NO_MEMORY_NEEDED,
            now=_BASE_TIME + timedelta(seconds=3),
        )

        p2 = await service.claim_or_resume_progress(
            "char_1", _make_request(turn_id="turn_2", input_version=1), now=_BASE_TIME + timedelta(seconds=10),
        )
        p2_step = RecallStep(
            step_index=1,
            assistant_text="按日期查日记",
            tool_executions=(
                RecallToolExecution(
                    tool_call_id="c2",
                    tool_name="list",
                    arguments={"kind": "daily", "date_from": "2026-08-20"},
                    status=ToolExecutionStatus.FALLBACK,
                    result_brief="发生日为空，改按获知日返回 2 篇日记",
                ),
            ),
        )
        await service.save_recall_step(
            p2.recall_id,
            execution_epoch=1,
            branch=RecallBranch.MEMORY,
            step=p2_step,
            branch_progress=MemoryBranchProgress().with_step(p2_step).with_selection(
                final_selection=MemoryFinalSelection(
                    reason=RecallReason.INCOMPLETE,
                    unresolved=("尚未核对 2026-07 的旧日记",),
                    next_turn_hint="已排查 8 月下旬日记无果，下轮请直接查 7 月日记，不要重搜 8 月。",
                ),
            ).to_branch_progress(),
            now=_BASE_TIME + timedelta(seconds=11),
        )
        await service.complete_recall_progress(
            p2.recall_id,
            execution_epoch=1,
            result_status=RecallStatus.INCOMPLETE,
            reason=RecallReason.INCOMPLETE,
            now=_BASE_TIME + timedelta(seconds=16),
        )

        # 按传入历史回合顺序读取（跳过没有已完成记录的 turn_missing）。
        histories = await service.read_recent_turn_histories(
            "conv_1", ("turn_1", "turn_missing", "turn_2"),
        )
        assert [h.turn_id for h in histories] == ["turn_1", "turn_2"]
        assert histories[0].input_version == 2
        assert histories[0].reason is RecallReason.NO_MEMORY_NEEDED
        assert histories[0].selection_payload is not None
        assert MemoryFinalSelection.from_dict(histories[0].selection_payload).next_turn_hint == "本轮只是闲聊问候，无需调记忆。"
        assert histories[1].reason is RecallReason.INCOMPLETE
        assert len(histories[1].steps) == 1
        assert histories[1].steps[0].tool_executions[0].status is ToolExecutionStatus.FALLBACK
        assert histories[1].selection_payload is not None
        assert "7 月日记" in MemoryFinalSelection.from_dict(histories[1].selection_payload).next_turn_hint


@pytest.mark.asyncio
async def test_cross_turn_tool_cache_and_version_cleanup(tmp_path: Path) -> None:
    async with open_sqlite(tmp_path / "tool_cache.db") as database:
        await migrate_recall(database)
        service = build_recall_progress_service(database)

        # 参数键顺序不同但语义完全一致时，应算出相同哈希并跨回合命中缓存。
        args_a = {"query": "暑期实习", "kinds": ["topic", "event_card"], "limit": 10}
        args_b = {"limit": 10, "kinds": ["topic", "event_card"], "query": "暑期实习"}
        assert RecallToolCacheRecord.compute_args_hash(args_a) == RecallToolCacheRecord.compute_args_hash(args_b)

        await service.save_tool_cache(
            "char_1",
            snapshot_version=5,
            tool_name="search",
            arguments=args_a,
            payload={"hits": [{"kind": "topic", "document_id": "topic_1", "score": 0.94}]},
            now=_BASE_TIME,
        )
        await service.save_tool_cache(
            "char_1",
            snapshot_version=8,
            tool_name="search",
            arguments=args_a,
            payload={"hits": [{"kind": "topic", "document_id": "topic_2", "score": 0.97}]},
            now=_BASE_TIME + timedelta(minutes=1),
        )

        hit_v5 = await service.read_tool_cache("char_1", 5, "search", args_b)
        assert hit_v5 is not None
        assert hit_v5.payload["hits"][0]["document_id"] == "topic_1"
        assert await service.read_tool_cache("char_1", 6, "search", args_b) is None

        # 快照可读下限推进到 8 后，低于 8 的旧版本缓存被清理，版本 8 仍保留。
        deleted = await service.cleanup_tool_cache_before_version("char_1", min_snapshot_version=8)
        assert deleted == 1
        assert await service.read_tool_cache("char_1", 5, "search", args_b) is None
        hit_v8 = await service.read_tool_cache("char_1", 8, "search", args_b)
        assert hit_v8 is not None
        assert hit_v8.payload["hits"][0]["document_id"] == "topic_2"


@pytest.mark.asyncio
async def test_reclaim_expired_running_recalls_unblocks_snapshot_cleanup(tmp_path: Path) -> None:
    async with open_sqlite(tmp_path / "cleanup.db") as database:
        await migrate_memory(database)
        await migrate_recall(database)

        # 构造一条已被替代超过 48 小时的旧快照历史区间（版本 [1, 2)）。
        async with database.transaction() as session:
            session.add(MemorySnapshotVersionRow(
                character_id="char_1",
                current_version=3,
                oldest_available_version=1,
                updated_at=_BASE_TIME - timedelta(hours=48),
            ))
            session.add(MemorySnapshotRow(
                character_id="char_1",
                memory_type="daily",
                document_id="daily_old",
                valid_from=1,
                valid_until=2,
                invalidated_at=_BASE_TIME - timedelta(hours=48),
                revision=1,
                memory_date=date(2026, 8, 20),
                updated_at=_BASE_TIME - timedelta(hours=48),
            ))

        recall_service = build_recall_progress_service(
            database,
            config=RecallConfig(search_timeout_seconds=15.0, orphan_grace_seconds=300.0),
        )
        snapshot_service = build_memory_snapshot_service(
            database,
            read_earliest_pinned_version=recall_service.read_earliest_pinned_snapshot_version,
        )

        # 1. 有活跃召回固定在版本 1 时，快照清理必须保住版本 [1, 2)。
        progress = await recall_service.claim_or_resume_progress(
            "char_1", _make_request(), now=_BASE_TIME,
        )
        await recall_service.pin_snapshot_version(
            progress.recall_id, execution_epoch=1, snapshot_version=1, now=_BASE_TIME,
        )
        blocked_results = await snapshot_service.cleanup_all_snapshot_histories(now=_BASE_TIME)
        assert len(blocked_results) == 1
        assert blocked_results[0].deleted_rows == 0

        # 2. 超过搜索截止时间（15s）+ 宽限期（300s）后，先回收滞留运行中召回，再清理快照即可成功删除。
        after_grace = _BASE_TIME + timedelta(seconds=316)
        reclaimed = await recall_service.reclaim_expired_running_recalls(now=after_grace)
        assert reclaimed == 1
        assert await recall_service.read_earliest_pinned_snapshot_version("char_1") is None

        cleaned_results = await snapshot_service.cleanup_all_snapshot_histories(now=after_grace)
        assert len(cleaned_results) == 1
        assert cleaned_results[0].deleted_rows == 1
        assert cleaned_results[0].oldest_available_version == 2
