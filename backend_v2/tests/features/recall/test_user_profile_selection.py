"""验证 10.4 用户画像在线选材分支（UserProfileSelectionService）的首屏目录、按栏目分页、上限 8 条、15 秒预算与强制交卷。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from contracts.character import CharacterProfile
from contracts.conversation import ContextMessage, ConversationContext
from contracts.memory import UserProfileCategory, UserProfileStatus
from contracts.recall import RecallRequest
from features.memory import build_memory_snapshot_service, migrate as migrate_memory
from features.memory.domain.profile import UserProfileDocument
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.store.orm_models import MemoryDocumentVersionRow, UserProfileFactRow
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from features.recall import RecallConfig, build_recall_progress_service, migrate as migrate_recall
from features.recall.branches.user_profile.domain.progress import UserProfileBranchProgress
from features.recall.branches.user_profile.domain.tools import RecallUserProfileCategory, UserProfileRecallTool
from features.recall.branches.user_profile.selection_service import UserProfileSelectionService
from features.recall.domain.execution import RecallStep, RecallToolExecution, ToolExecutionStatus
from features.recall.domain.progress import RecallBranch
from features.recall.domain.selection import RecallReason, SelectionStepInput, SelectionStepResponse
from features.recall.input_processors import RecallContextInputProcessor
from features.recall.store.orm_models import RecallBranchProgressRow, RecallStepRow
from features.recall.writer import RecallWriter
from infrastructure.sqlite import open_sqlite
from shared.llm import LlmToolCall
from sqlalchemy import select


def _utc(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 4, day, hour, 0, tzinfo=timezone.utc)


def _character() -> CharacterProfile:
    return CharacterProfile("小雨", "阿风", "温柔但直接的伙伴", "自然对话")


async def _claim_context_and_branch(
    progress_service,
    *,
    character_id: str = "c1",
    snapshot_version: int = 1,
    turn_id: str = "t1",
    retry_count: int = 0,
    now: datetime | None = None,
    search_deadline: datetime | None = None,
):
    current = now or _utc(20, 12)
    claimed = await progress_service.claim_or_resume_progress(
        character_id,
        RecallRequest(
            conversation_id="conv-1",
            turn_id=turn_id,
            input_version=1,
            job_id=f"job-{turn_id}",
            retry_count=retry_count,
        ),
        now=current,
    )
    if claimed.snapshot_version is None:
        await progress_service.pin_snapshot_version(
            claimed.recall_id,
            execution_epoch=claimed.execution_epoch,
            snapshot_version=snapshot_version,
            now=current,
        )
    context = RecallContextInputProcessor.build_context(
        recall_id=claimed.recall_id,
        execution_epoch=claimed.execution_epoch,
        character_id=character_id,
        conversation_id=claimed.conversation_id,
        turn_id=claimed.turn_id,
        input_version=claimed.input_version,
        snapshot_version=snapshot_version,
        search_deadline_at=search_deadline or claimed.search_deadline_at,
        character_profile=_character(),
        conversation_context=ConversationContext(
            history=(
                ContextMessage(role="user", content="最近有点焦虑", created_at=_utc(20, 10)),
                ContextMessage(role="assistant", content="慢慢说，我在听。", created_at=_utc(20, 10)),
            ),
            current_input=(
                ContextMessage(role="user", content="帮我直接说说怎么改方案吧，别绕弯子", created_at=_utc(20, 11)),
            ),
            predecessor_window_id=None,
        ),
        predecessor_summary="前一天聊过方案结构调整。",
    )
    branch = UserProfileBranchProgress.from_branch_progress(
        claimed.branch_progress(RecallBranch.USER_PROFILE),
    )
    return context, branch


class _ScriptedRecallWriter(RecallWriter):
    """按脚本依次返回选材模型响应并记录每步收到的输入。"""

    def __init__(self, responses: list[SelectionStepResponse | BaseException]) -> None:
        self._responses = list(responses)
        self.calls: list[SelectionStepInput] = []

    async def generate_preflight_query(self, preflight_query_input):
        raise AssertionError("UserProfileSelectionService 不调用首轮语义查询生成")

    async def request_selection_step(self, step_input: SelectionStepInput) -> SelectionStepResponse:
        self.calls.append(step_input)
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def generate_summary(self, summary_input):
        raise AssertionError("UserProfileSelectionService 不调用总结生成")


async def _seed_user_profiles(
    db,
    items: list[tuple[str, UserProfileCategory, str, str, UserProfileStatus]],
    *,
    character_id: str = "c1",
) -> int:
    """向真实 SQLite 写入多条用户画像并推进 MVCC 快照，返回最新快照版本号。"""
    changes: list[MemorySnapshotChange] = []
    async with db.transaction() as session:
        for index, (fact_id, category, name, statement, status) in enumerate(items, start=1):
            acquired = _utc(index)
            doc = UserProfileDocument(
                fact_id=fact_id,
                character_id=character_id,
                category=category,
                name=name,
                statement=statement,
                acquired_at=acquired,
                rationale=f"原因-{fact_id}",
                usage_scenarios=(f"适用场景-{fact_id}",),
                evidence_turn_ids=(f"turn-{index}",),
                evidence_quotes=(f"内部原话不应泄露-{fact_id}",),
                status=status,
            )
            session.add(UserProfileFactRow(
                fact_id=fact_id,
                character_id=character_id,
                category=category.value,
                name=name,
                status=status.value,
                current_revision=1,
                content_hash=doc.content_hash(),
                first_seen_at=acquired,
                acquired_at=acquired,
                created_at=acquired,
                updated_at=acquired,
            ))
            session.add(MemoryDocumentVersionRow(
                document_id=fact_id,
                revision=1,
                kind="profile",
                parent_revision=None,
                content_hash=doc.content_hash(),
                document_json=doc.to_json(),
                format_version=1,
                created_at=acquired,
            ))
            if status is UserProfileStatus.ACTIVE:
                changes.append(MemorySnapshotChange(
                    SnapshotMemoryType.PROFILE, fact_id, 1, updated_at=acquired,
                ))
        if changes:
            return await SnapshotUpdating(session).run(character_id, tuple(changes), now=_utc(25))
    return 0


def _tool_call(call_id: str, tool: UserProfileRecallTool, payload: dict[str, Any]) -> LlmToolCall:
    return LlmToolCall(
        id=call_id,
        name=tool.value,
        arguments=json.dumps(payload, ensure_ascii=False),
    )


async def test_zero_user_profiles_short_circuits_without_calling_model(tmp_path):
    """快照版本为 0 或当前快照无有效用户画像时直接返回 EMPTY_STORE，不调用模型。"""
    async with open_sqlite(tmp_path / "empty.db") as db:
        await migrate_memory(db)
        await migrate_recall(db)
        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)
        writer = _ScriptedRecallWriter([])
        service = UserProfileSelectionService(
            writer=writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None),
        )

        # 版本为 0 直接短路。
        ctx_zero, branch_zero = await _claim_context_and_branch(
            progress_service, snapshot_version=0, turn_id="t-zero",
        )
        outcome_zero = await service.select_user_profiles(ctx_zero, branch_zero, clock=lambda: _utc(20, 12))
        assert outcome_zero.final_selection.reason is RecallReason.EMPTY_STORE
        assert outcome_zero.step_count == 0
        assert writer.calls == []

        # 先建立有效用户画像再将其归档（快照推进至版本 2，当前无任何有效画像），同样应直接短路。
        await _seed_user_profiles(
            db,
            [("p-arch", UserProfileCategory.HABITS_ROUTINES, "已归档习惯", "旧习惯", UserProfileStatus.ACTIVE)],
        )
        async with db.transaction() as session:
            archived_version = await SnapshotUpdating(session).run(
                "c1",
                (MemorySnapshotChange(SnapshotMemoryType.PROFILE, "p-arch", None, updated_at=_utc(26)),),
                now=_utc(26),
            )
        ctx_arch, branch_arch = await _claim_context_and_branch(
            progress_service, snapshot_version=archived_version, turn_id="t-arch",
        )
        outcome_no_active = await service.select_user_profiles(
            ctx_arch, branch_arch, clock=lambda: _utc(20, 12),
        )
        assert outcome_no_active.final_selection.reason is RecallReason.EMPTY_STORE
        assert outcome_no_active.step_count == 0
        assert writer.calls == []


async def test_small_directory_inlines_only_active_user_profiles_and_finishes_in_one_step(tmp_path):
    """小目录首屏直接列出全部有效用户画像并分配独立编号，归档画像与内部原话均不泄露，模型一步交卷。"""
    async with open_sqlite(tmp_path / "small.db") as db:
        await migrate_memory(db)
        await migrate_recall(db)
        version = await _seed_user_profiles(
            db,
            [
                ("p1", UserProfileCategory.COMMUNICATION_STYLE, "偏好直接给结论", "讨论问题时希望先给结论再展开。", UserProfileStatus.ACTIVE),
                ("p2", UserProfileCategory.EMOTIONS_BOUNDARIES, "讨厌被说教", "焦虑时反感居高临下的说教。", UserProfileStatus.ACTIVE),
                ("p3", UserProfileCategory.HABITS_ROUTINES, "旧作息", "以前喜欢早起。", UserProfileStatus.ARCHIVED),
            ],
        )
        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)
        writer = _ScriptedRecallWriter([
            SelectionStepResponse(
                tool_calls=(
                    _tool_call(
                        "call-1",
                        UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION,
                        {
                            "reason_code": "selected",
                            "selected": [
                                {"id": 1, "reason": "用户明确要求直接给方案别绕弯子"},
                            ],
                            "unresolved": [],
                            "next_turn_hint": "",
                        },
                    ),
                ),
            ),
        ])
        service = UserProfileSelectionService(
            writer=writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None, user_profile_inline_directory_limit=30),
        )

        ctx, branch = await _claim_context_and_branch(progress_service, snapshot_version=version)
        outcome = await service.select_user_profiles(ctx, branch, clock=lambda: _utc(20, 12))

        assert outcome.step_count == 1
        assert outcome.final_selection.reason is RecallReason.SELECTED
        assert len(outcome.final_selection.selected) == 1
        assert len(outcome.numbering.items) == 2

        # 核对首屏载荷：有 USER_PROFILE_DIRECTORY、无 OVERVIEW、无归档条目、无内部原话。
        initial_user_text = writer.calls[0].messages[1].content
        assert "内部原话不应泄露" not in initial_user_text
        assert "旧作息" not in initial_user_text
        initial_payload = json.loads(initial_user_text)
        assert "USER_PROFILE_DIRECTORY" in initial_payload
        assert "USER_PROFILE_CATEGORY_OVERVIEW" not in initial_payload
        assert [item["id"] for item in initial_payload["USER_PROFILE_DIRECTORY"]] == [1, 2]
        assert outcome.selected_fact_refs() == ((outcome.numbering.resolve(1).fact_id, 1),)


async def test_large_directory_overview_paginates_category_and_rejects_mismatched_cursor(tmp_path):
    """大目录首屏仅给 7 栏目概览，模型按栏目分页读取，防串栏目游标并正确提交跨页编号。"""
    async with open_sqlite(tmp_path / "large.db") as db:
        await migrate_memory(db)
        await migrate_recall(db)
        version = await _seed_user_profiles(
            db,
            [
                ("p1", UserProfileCategory.COMMUNICATION_STYLE, "风格1", "先给结论。", UserProfileStatus.ACTIVE),
                ("p2", UserProfileCategory.COMMUNICATION_STYLE, "风格2", "少用客套话。", UserProfileStatus.ACTIVE),
                ("p3", UserProfileCategory.COMMUNICATION_STYLE, "风格3", "解释代码要举具体例子。", UserProfileStatus.ACTIVE),
                ("p4", UserProfileCategory.HABITS_ROUTINES, "作息1", "深夜工作效率高。", UserProfileStatus.ACTIVE),
            ],
        )
        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)
        writer = _ScriptedRecallWriter([
            SelectionStepResponse(
                tool_calls=(
                    _tool_call(
                        "c-read-1",
                        UserProfileRecallTool.READ_USER_PROFILE_CATEGORY,
                        {"category": "communication_style", "reason": "核对沟通风格"},
                    ),
                ),
            ),
            SelectionStepResponse(
                tool_calls=(
                    _tool_call(
                        "c-bad-cursor",
                        UserProfileRecallTool.READ_USER_PROFILE_CATEGORY,
                        {"category": "habits_routines", "reason": "误用旧游标", "cursor": "c1"},
                    ),
                    _tool_call(
                        "c-read-2",
                        UserProfileRecallTool.READ_USER_PROFILE_CATEGORY,
                        {"category": "communication_style", "reason": "查看沟通风格下一页", "cursor": "c1"},
                    ),
                ),
            ),
            SelectionStepResponse(
                tool_calls=(
                    _tool_call(
                        "c-finish",
                        UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION,
                        {
                            "reason_code": "selected",
                            "selected": [
                                {"id": 1, "reason": "第一页命中的偏好"},
                                {"id": 3, "reason": "第二页命中的偏好"},
                            ],
                            "unresolved": [],
                        },
                    ),
                ),
            ),
        ])
        service = UserProfileSelectionService(
            writer=writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(
                _env_file=None,
                user_profile_inline_directory_limit=2,
                user_profile_category_page_size=2,
            ),
        )

        ctx, branch = await _claim_context_and_branch(progress_service, snapshot_version=version)
        outcome = await service.select_user_profiles(ctx, branch, clock=lambda: _utc(20, 12))

        assert outcome.step_count == 3
        assert outcome.final_selection.reason is RecallReason.SELECTED
        assert [item.id for item in outcome.final_selection.selected] == [1, 3]
        assert len(outcome.selected_fact_refs()) == 2

        initial_payload = json.loads(writer.calls[0].messages[1].content)
        assert "USER_PROFILE_CATEGORY_OVERVIEW" in initial_payload
        assert "USER_PROFILE_DIRECTORY" not in initial_payload
        counts = {entry["category"]: entry["count"] for entry in initial_payload["USER_PROFILE_CATEGORY_OVERVIEW"]}
        assert counts["communication_style"] == 3
        assert counts["habits_routines"] == 1
        assert counts["identity_background"] == 0

        step3_messages = writer.calls[2].messages
        tool_contents = {
            msg.tool_call_id: json.loads(msg.content)
            for msg in step3_messages
            if msg.role == "tool"
        }
        assert tool_contents["c-read-1"]["has_more"] is True
        assert tool_contents["c-read-1"]["next_cursor"] == "c1"
        assert "errors" in tool_contents["c-bad-cursor"]
        assert tool_contents["c-read-2"]["has_more"] is False
        assert [item["id"] for item in tool_contents["c-read-2"]["items"]] == [3]


async def test_max_8_selection_limit_unshown_id_and_mixed_batch_rejection(tmp_path):
    """终选超过 8 条、提交未展示编号、与读取工具混批均会被拒绝并允许模型纠正后通过。"""
    async with open_sqlite(tmp_path / "limits.db") as db:
        await migrate_memory(db)
        await migrate_recall(db)
        seeded = [
            (f"p{i}", UserProfileCategory.PERSONALITY_VALUES, f"特质{i}", f"结论{i}", UserProfileStatus.ACTIVE)
            for i in range(1, 11)
        ]
        version = await _seed_user_profiles(db, seeded)
        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)

        writer = _ScriptedRecallWriter([
            SelectionStepResponse(
                tool_calls=(
                    _tool_call(
                        "mix-1",
                        UserProfileRecallTool.READ_USER_PROFILE_CATEGORY,
                        {"category": "personality_values", "reason": "多读一次"},
                    ),
                    _tool_call(
                        "mix-2",
                        UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION,
                        {"reason_code": "selected", "selected": [{"id": 1, "reason": "理由"}]},
                    ),
                ),
            ),
            SelectionStepResponse(
                tool_calls=(
                    _tool_call(
                        "over-1",
                        UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION,
                        {
                            "reason_code": "selected",
                            "selected": [{"id": i, "reason": f"理由{i}"} for i in range(1, 9)]
                            + [{"id": 99, "reason": "编造编号"}],
                        },
                    ),
                ),
            ),
            SelectionStepResponse(
                tool_calls=(
                    _tool_call(
                        "ok-1",
                        UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION,
                        {
                            "reason_code": "selected",
                            "selected": [{"id": i, "reason": f"理由{i}"} for i in range(1, 9)],
                        },
                    ),
                ),
            ),
        ])
        service = UserProfileSelectionService(
            writer=writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(
                _env_file=None,
                user_profile_selection_max_items=8,
                user_profile_inline_directory_limit=30,
            ),
        )

        ctx, branch = await _claim_context_and_branch(progress_service, snapshot_version=version)
        outcome = await service.select_user_profiles(ctx, branch, clock=lambda: _utc(20, 12))

        assert outcome.step_count == 3
        assert outcome.final_selection.reason is RecallReason.SELECTED
        assert len(outcome.final_selection.selected) == 8

        step3_tools = {
            msg.tool_call_id: json.loads(msg.content)
            for msg in writer.calls[2].messages
            if msg.role == "tool"
        }
        assert "errors" in step3_tools["mix-1"]
        assert "errors" in step3_tools["mix-2"]
        assert step3_tools["over-1"]["accepted"] is False
        assert any("8" in err for err in step3_tools["over-1"]["errors"])
        assert any("#99" in err for err in step3_tools["over-1"]["errors"])


async def test_15s_timeout_triggers_forced_submission_and_incomplete_fallback(tmp_path):
    """搜索预算耗尽后切入仅暴露 finish_user_profile_selection 的强制交卷；仍超时时降级为 INCOMPLETE。"""
    async with open_sqlite(tmp_path / "timeout.db") as db:
        await migrate_memory(db)
        await migrate_recall(db)
        version = await _seed_user_profiles(
            db,
            [("p1", UserProfileCategory.COMMUNICATION_STYLE, "偏好直接", "先给结论。", UserProfileStatus.ACTIVE)],
        )
        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)

        writer_success = _ScriptedRecallWriter([
            asyncio.TimeoutError(),
            SelectionStepResponse(
                tool_calls=(
                    _tool_call("forced-ok", UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION, {
                        "reason_code": "selected",
                        "selected": [{"id": 1, "reason": "强制交卷提交已见条目"}],
                    }),
                ),
            ),
        ])
        service_success = UserProfileSelectionService(
            writer=writer_success,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None, search_timeout_seconds=15.0),
        )
        now = _utc(20, 12)
        ctx_ok, branch_ok = await _claim_context_and_branch(
            progress_service, snapshot_version=version, turn_id="t-ok", now=now,
            search_deadline=now + timedelta(seconds=15),
        )
        outcome_success = await service_success.select_user_profiles(ctx_ok, branch_ok, clock=lambda: now)
        assert outcome_success.final_selection.reason is RecallReason.SELECTED
        forced_call = writer_success.calls[1]
        assert [tool["function"]["name"] for tool in forced_call.tools] == [
            UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION.value,
        ]
        assert forced_call.timeout_seconds == 5.0

        writer_fallback = _ScriptedRecallWriter([asyncio.TimeoutError(), asyncio.TimeoutError()])
        service_fallback = UserProfileSelectionService(
            writer=writer_fallback,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None, search_timeout_seconds=15.0),
        )
        ctx_fb, branch_fb = await _claim_context_and_branch(
            progress_service, snapshot_version=version, turn_id="t-fb", now=now,
            search_deadline=now + timedelta(seconds=15),
        )
        outcome_fallback = await service_fallback.select_user_profiles(ctx_fb, branch_fb, clock=lambda: now)
        assert outcome_fallback.final_selection.reason is RecallReason.INCOMPLETE
        assert outcome_fallback.final_selection.selected == ()
        assert outcome_fallback.final_selection.unresolved
        async with db.db_session() as session:
            fb_row = await session.get(RecallBranchProgressRow, (ctx_fb.recall_id, "user_profile"))
            assert fb_row is not None and fb_row.degraded == 1


async def test_cancelled_error_propagates_immediately(tmp_path):
    """外层取消信号（如用户追加新消息或租约丢失）绝不被吞掉。"""
    async with open_sqlite(tmp_path / "cancel.db") as db:
        await migrate_memory(db)
        await migrate_recall(db)
        version = await _seed_user_profiles(
            db,
            [("p1", UserProfileCategory.IDENTITY_BACKGROUND, "研究生", "在读研究生。", UserProfileStatus.ACTIVE)],
        )
        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)
        writer = _ScriptedRecallWriter([asyncio.CancelledError()])
        service = UserProfileSelectionService(
            writer=writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None),
        )
        ctx, branch = await _claim_context_and_branch(progress_service, snapshot_version=version)
        with pytest.raises(asyncio.CancelledError):
            await service.select_user_profiles(ctx, branch, clock=lambda: _utc(20, 12))


async def test_user_profile_persists_steps_during_loop_and_replays_after_crash(tmp_path):
    """画像探索期间实时落库步骤与分支进度；第 2 轮崩溃重启后直接重放第 1 步，不重复调用模型。"""
    async with open_sqlite(tmp_path / "profile_replay.db") as db:
        await migrate_memory(db)
        await migrate_recall(db)
        version = await _seed_user_profiles(
            db,
            [
                ("p1", UserProfileCategory.COMMUNICATION_STYLE, "先给结论", "偏好直接给结论。", UserProfileStatus.ACTIVE),
                ("p2", UserProfileCategory.HABITS_ROUTINES, "晚睡习惯", "经常凌晨写代码。", UserProfileStatus.ACTIVE),
                ("p3", UserProfileCategory.INTERESTS_TASTES, "喜欢桌宠", "正在做桌宠项目。", UserProfileStatus.ACTIVE),
            ],
        )
        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)
        now = _utc(20, 12)

        # 第 1 次执行：第 1 步读取 communication_style，第 2 步模型调用时查库验证已落库，随后模拟中断。
        step2_observed_steps: list[int] = []

        class _CrashOnStep2Writer(RecallWriter):
            def __init__(self) -> None:
                self.call_count = 0

            async def generate_preflight_query(self, preflight_query_input):
                raise AssertionError("not used")

            async def generate_summary(self, summary_input):
                raise AssertionError("not used")

            async def request_selection_step(self, step_input: SelectionStepInput) -> SelectionStepResponse:
                self.call_count += 1
                if self.call_count == 1:
                    return SelectionStepResponse(
                        reasoning_content="先查沟通风格栏目",
                        tool_calls=(
                            _tool_call(
                                "up-1",
                                UserProfileRecallTool.READ_USER_PROFILE_CATEGORY,
                                {"category": "communication_style", "reason": "核对沟通风格"},
                            ),
                        ),
                    )
                async with db.db_session() as session:
                    rows = (await session.scalars(
                        select(RecallStepRow).where(RecallStepRow.branch == "user_profile")
                    )).all()
                    step2_observed_steps.extend(row.step_index for row in rows)
                raise asyncio.CancelledError()

        ctx1, branch1 = await _claim_context_and_branch(
            progress_service, snapshot_version=version, turn_id="t-crash", retry_count=0, now=now,
        )
        service1 = UserProfileSelectionService(
            writer=_CrashOnStep2Writer(),
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None, user_profile_inline_directory_limit=2),
        )
        with pytest.raises(asyncio.CancelledError):
            await service1.select_user_profiles(ctx1, branch1, clock=lambda: now)

        # 验证第 2 轮调用期间数据库已存在第 1 步画像记录。
        assert step2_observed_steps == [1]

        # 第 2 次换手恢复（epoch=2）：只调用 1 次模型直接交卷，不重跑第 1 步。
        ctx2, branch2 = await _claim_context_and_branch(
            progress_service, snapshot_version=version, turn_id="t-crash", retry_count=1, now=now,
        )
        assert len(branch2.steps) == 1
        assert branch2.steps[0].tool_executions[0].status is ToolExecutionStatus.OK

        resume_writer = _ScriptedRecallWriter([
            SelectionStepResponse(
                tool_calls=(
                    _tool_call(
                        "up-finish",
                        UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION,
                        {
                            "reason_code": "selected",
                            "selected": [{"id": 1, "reason": "恢复重放拿到第 1 步编号"}],
                        },
                    ),
                ),
            ),
        ])
        service2 = UserProfileSelectionService(
            writer=resume_writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None, user_profile_inline_directory_limit=2),
        )
        outcome = await service2.select_user_profiles(ctx2, branch2, clock=lambda: now)
        assert outcome.final_selection.reason is RecallReason.SELECTED
        assert outcome.selected_fact_refs() == (("p1", 1),)
        assert len(resume_writer.calls) == 1
        assert any(msg.role == "tool" and msg.tool_call_id == "up-1" for msg in resume_writer.calls[0].messages)


async def test_user_profile_crash_recovery_replays_pending_tool_step(tmp_path):
    """画像第 1 步模型刚提出工具调用（PENDING）即崩溃，恢复时自动补跑工具并回写 OK。"""
    async with open_sqlite(tmp_path / "profile_pending.db") as db:
        await migrate_memory(db)
        await migrate_recall(db)
        version = await _seed_user_profiles(
            db,
            [
                ("p1", UserProfileCategory.COMMUNICATION_STYLE, "先给结论", "偏好直接给结论。", UserProfileStatus.ACTIVE),
                ("p2", UserProfileCategory.HABITS_ROUTINES, "晚睡习惯", "经常凌晨写代码。", UserProfileStatus.ACTIVE),
                ("p3", UserProfileCategory.INTERESTS_TASTES, "喜欢桌宠", "正在做桌宠项目。", UserProfileStatus.ACTIVE),
            ],
        )
        snapshot_service = build_memory_snapshot_service(db)
        progress_service = build_recall_progress_service(db)
        now = _utc(20, 12)

        ctx1, branch1 = await _claim_context_and_branch(
            progress_service, snapshot_version=version, turn_id="t-pending", retry_count=0, now=now,
        )
        pending_step = RecallStep(
            step_index=1,
            reasoning_content="准备读取沟通风格",
            tool_executions=(
                RecallToolExecution(
                    tool_call_id="up-pending",
                    tool_name=UserProfileRecallTool.READ_USER_PROFILE_CATEGORY.value,
                    arguments={"category": "communication_style", "reason": "查沟通风格"},
                ),
            ),
        )
        await progress_service.save_recall_step(
            ctx1.recall_id,
            execution_epoch=ctx1.execution_epoch,
            branch=RecallBranch.USER_PROFILE,
            step=pending_step,
            branch_progress=branch1.with_step(pending_step).to_branch_progress(),
            now=now,
        )

        ctx2, branch2 = await _claim_context_and_branch(
            progress_service, snapshot_version=version, turn_id="t-pending", retry_count=1, now=now,
        )
        assert len(branch2.pending_tool_executions()) == 1

        writer = _ScriptedRecallWriter([
            SelectionStepResponse(
                tool_calls=(
                    _tool_call(
                        "up-fin",
                        UserProfileRecallTool.FINISH_USER_PROFILE_SELECTION,
                        {"reason_code": "selected", "selected": [{"id": 1, "reason": "补跑工具后提交"}]},
                    ),
                ),
            ),
        ])
        service = UserProfileSelectionService(
            writer=writer,
            list_user_profiles=snapshot_service.list_snapshot_user_profiles,
            count_by_category=snapshot_service.count_user_profiles_by_category,
            progress_service=progress_service,
            config=RecallConfig(_env_file=None, user_profile_inline_directory_limit=2),
        )
        outcome = await service.select_user_profiles(ctx2, branch2, clock=lambda: now)
        assert outcome.final_selection.reason is RecallReason.SELECTED
        assert outcome.selected_fact_refs() == (("p1", 1),)

        _, branch_after = await _claim_context_and_branch(
            progress_service, snapshot_version=version, turn_id="t-pending", retry_count=2, now=now,
        )
        assert branch_after.steps[0].tool_executions[0].status is ToolExecutionStatus.OK


def test_profile_tool_categories_match_memory_contract():
    """画像工具与快照契约之间的栏目转换必须双向无损。"""
    assert {category.value for category in RecallUserProfileCategory} == {
        category.value for category in UserProfileCategory
    }
