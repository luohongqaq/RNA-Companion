"""验证 09.9 跨模块在线记忆召回验收场景。

覆盖固定快照双版本并发隔离、快照清理保护与 24h 回收、仅 Daily 记忆无向量召回、
日常问候 `context_sufficient` 跳过总结，以及总结持续失败时降级继续回复。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from contracts.character import CharacterProfile, CharacterVisuals, VisualOption
from contracts.conversation import MessageCommand
from contracts.memory import SnapshotListRequest
from contracts.recall import RecallRequest, RecallStatus
from features.conversation import (
    ReplyJobExecutor,
    build_conversation_services,
    migrate as migrate_conversation,
)
from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
from features.memory import build_memory_snapshot_service, migrate as migrate_memory
from features.memory.domain.daily.document import (
    DailyDocument,
    DailyMoment,
    MomentKind,
)
from features.memory.domain.event.card import CardActor, CardEvent, EventCard
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.domain.topic.document import (
    TopicCurrentState,
    TopicDocument,
    TopicEntry,
    TopicEntryKind,
    TopicIdentity,
)
from features.memory.store.orm_models import MemoryDocumentVersionRow
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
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
from features.recall.domain.selection import SelectionStepInput, SelectionStepResponse
from features.recall.domain.summary import RecallSummaryInput, RecallSummaryResponse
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
from features.reply.stub_writer import StubReplyWriter
from infrastructure.sqlite import open_sqlite
from shared.jobs import REPLY_LEASE
from shared.time import BackendTime
from shared.llm import LlmToolCall

_BASE_TIME = datetime(2026, 8, 25, 10, 0, tzinfo=timezone.utc)


class _SimpleCounter:
    version = "test-counter-v1"

    def count(self, text: str) -> int:
        return len(text)

    def count_messages(self, messages: tuple[tuple[str, str], ...]) -> int:
        return sum(len(role) + len(content) for role, content in messages)

    def find_prefix_end(self, text: str, max_tokens: int) -> int:
        return min(len(text), max(0, max_tokens))


class _ScriptedGateway(RecallWriter):
    """按脚本驱动查询、选材和总结的模型替身。"""

    def __init__(
        self,
        *,
        preflight_query: str | None = None,
        selection_steps: list[SelectionStepResponse] | None = None,
        summary_responses: list[RecallSummaryResponse | BaseException] | None = None,
    ) -> None:
        self._preflight_query = preflight_query
        self._selection_steps = list(selection_steps or [])
        self._summary_responses = list(summary_responses or [])
        self.preflight_calls = 0
        self.selection_calls = 0
        self.summary_calls = 0

    async def generate_preflight_query(
        self, preflight_query_input: PreflightQueryInput,
    ) -> RecallQueryRecord:
        self.preflight_calls += 1
        return RecallQueryRecord(query=self._preflight_query, source=QuerySource.MODEL)

    async def request_selection_step(
        self, step_input: SelectionStepInput,
    ) -> SelectionStepResponse:
        self.selection_calls += 1
        return self._selection_steps.pop(0)

    async def generate_summary(
        self, summary_input: RecallSummaryInput,
    ) -> RecallSummaryResponse:
        self.summary_calls += 1
        outcome = self._summary_responses.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _profile() -> CharacterProfile:
    return CharacterProfile(
        name="小忆",
        user_appellation="你",
        card="温柔细心的伙伴",
        system_prompt="保持自然真诚。",
    )


def _visuals() -> CharacterVisuals:
    return CharacterVisuals(
        outfits=(VisualOption("outfit_01", "日常", "日常穿搭"),),
        poses=(VisualOption("pose_a", "站立", "自然站立"),),
        expressions=(VisualOption("expr_010", "开心", "开心微笑"),),
        backgrounds=(VisualOption("study", "书房", "温馨书房"),),
        default_background_id="study",
        default_outfit_id="outfit_01",
        default_pose_id="pose_a",
        default_expression_id="expr_010",
        assets=(),
    )


def _daily_doc(memory_date: date, title: str, text: str) -> DailyDocument:
    return DailyDocument(
        memory_date=memory_date,
        source_window_ids=("win_1",),
        title=title,
        memorable_moments=(
            DailyMoment(
                kind=MomentKind.RELATIONSHIP,
                text=text,
                source_turn_ids=("turn_1",),
            ),
        ),
    )


def _event_card(card_id: str, name: str, acquire_date: date, statement: str) -> EventCard:
    return EventCard(
        card_id=card_id,
        character_id="char_accept",
        name=name,
        events=(
            CardEvent(
                entry_id="ev_1",
                actor=CardActor.USER,
                statement=statement,
                acquire_time=acquire_date,
                source_turn_ids=("turn_1",),
                evidence_quotes=("原话记录",),
            ),
        ),
        plans=(),
    )


def _topic_doc(topic_id: str, title: str, acquire_date: date, statement: str) -> TopicDocument:
    return TopicDocument(
        topic_id=topic_id,
        character_id="char_accept",
        name=title,
        identity=TopicIdentity(
            description=f"{title}相关主线",
            source_turn_ids=("turn_1",),
            evidence_quotes=("主题原话",),
        ),
        current_state=TopicCurrentState(text=f"{title}持续推进中", source_entry_ids=("te_1",)),
        entries=(
            TopicEntry(
                entry_id="te_1",
                kind=TopicEntryKind.EVENT,
                actor=CardActor.USER,
                statement=statement,
                acquire_time=acquire_date,
                source_turn_ids=("turn_1",),
                evidence_quotes=("主题条目原话",),
            ),
        ),
    )


async def _seed_daily(db, memory_date: date, doc_id: str, revision: int, doc: DailyDocument, now: datetime) -> int:
    async with db.transaction() as session:
        session.add(
            MemoryDocumentVersionRow(
                document_id=doc_id,
                revision=revision,
                kind="daily",
                parent_revision=None,
                content_hash=doc.content_hash(),
                document_json=doc.to_json(),
                format_version=1,
                created_at=now,
            )
        )
        version = await SnapshotUpdating(session).run(
            "char_accept",
            [
                MemorySnapshotChange(
                    SnapshotMemoryType.DAILY,
                    doc_id,
                    revision,
                    memory_date=memory_date,
                    updated_at=now,
                )
            ],
            now,
        )
    assert version is not None
    return version


async def _seed_event(db, card: EventCard, revision: int, now: datetime) -> int:
    async with db.transaction() as session:
        session.add(
            MemoryDocumentVersionRow(
                document_id=card.card_id,
                revision=revision,
                kind="event",
                parent_revision=None,
                content_hash=card.content_hash(),
                document_json=card.to_json(),
                format_version=1,
                created_at=now,
            )
        )
        version = await SnapshotUpdating(session).run(
            "char_accept",
            [
                MemorySnapshotChange(
                    SnapshotMemoryType.EVENT,
                    card.card_id,
                    revision,
                    memory_date=card.events[0].acquire_time,
                    updated_at=now,
                )
            ],
            now,
        )
    assert version is not None
    return version


async def _link_event_into_topic(
    db, card: EventCard, topic: TopicDocument, *, topic_revision: int, now: datetime,
) -> int:
    async with db.transaction() as session:
        session.add(
            MemoryDocumentVersionRow(
                document_id=topic.topic_id,
                revision=topic_revision,
                kind="topic",
                parent_revision=None,
                content_hash=topic.content_hash(),
                document_json=topic.to_json(),
                format_version=1,
                created_at=now,
            )
        )
        version = await SnapshotUpdating(session).run(
            "char_accept",
            [
                MemorySnapshotChange(
                    SnapshotMemoryType.TOPIC,
                    topic.topic_id,
                    topic_revision,
                    updated_at=now,
                ),
                MemorySnapshotChange(
                    SnapshotMemoryType.EVENT,
                    card.card_id,
                    1,
                    linked_topic_id=topic.topic_id,
                    memory_date=card.events[0].acquire_time,
                    updated_at=now,
                ),
            ],
            now,
        )
    assert version is not None
    return version


def _build_recall_service(
    *,
    progress_service,
    snapshot_service,
    conv_services,
    gateway: RecallWriter,
    search_mock: AsyncMock | None = None,
) -> RecallService:
    config = RecallConfig(search_timeout_seconds=15.0)
    counter = _SimpleCounter()
    material_reader = RecallMaterialReader(
        snapshot_service.get_snapshot_event_card,
        snapshot_service.get_snapshot_topic,
        counter,
    )
    semantic_handler = SemanticSearchToolHandler(
        search_memories=search_mock or AsyncMock(return_value=()),
        material_reader=material_reader,
        counter=counter,
        config=config,
        read_tool_cache=progress_service.read_tool_cache,
        save_tool_cache=progress_service.save_tool_cache,
    )
    tool_executor = MemoryToolExecutor(
        semantic_search_handler=semantic_handler,
        keyword_search_handler=KeywordSearchToolHandler(
            search_dailies=snapshot_service.search_snapshot_dailies,
            search_event_cards=snapshot_service.search_snapshot_event_cards,
            search_topic_day_blocks=snapshot_service.search_snapshot_topic_day_blocks,
            counter=counter,
            config=config,
        ),
        list_handler=ListToolHandler(
            list_daily_details=snapshot_service.list_snapshot_daily_details,
            list_event_cards=snapshot_service.list_snapshot_event_cards,
            list_topic_overviews=snapshot_service.list_snapshot_topic_overviews,
            counter=counter,
            config=config,
        ),
        expand_handler=ExpandToolHandler(
            read_daily=snapshot_service.get_snapshot_daily,
            read_daily_by_date=snapshot_service.get_snapshot_daily_by_date,
            read_event_card=snapshot_service.get_snapshot_event_card,
            read_topic_timeline=snapshot_service.read_snapshot_topic_timeline,
            counter=counter,
            config=config,
        ),
        finish_handler=FinishSelectionToolHandler(config=config),
    )
    preflight_service = MemoryPreflightService(
        read_snapshot_coverage=snapshot_service.read_snapshot_coverage,
        writer=gateway,
        semantic_search_handler=semantic_handler,
        config=config,
    )
    selection_service = MemorySelectionService(
        writer=gateway,
        tool_executor=tool_executor,
        progress_service=progress_service,
        config=config,
    )
    summary_service = RecallSummaryService(
        read_daily=snapshot_service.get_snapshot_daily,
        read_daily_by_date=snapshot_service.get_snapshot_daily_by_date,
        read_event_card=snapshot_service.get_snapshot_event_card,
        read_topic=snapshot_service.get_snapshot_topic,
        writer=gateway,
        counter=counter,
        config=config,
    )
    return RecallService(
        progress_service=progress_service,
        context_input_processor=RecallContextInputProcessor(
            get_turn_context=conv_services.context.get_turn_context,
            read_profile=AsyncMock(return_value=_profile()),
        ),
        memory_recall_service=MemoryRecallService(
            progress_service=progress_service,
            preflight_service=preflight_service,
            selection_service=selection_service,
            list_recent_adopted_turn_ids=conv_services.context.list_recent_adopted_turn_ids,
        ),
        summary_service=summary_service,
        get_conversation=conv_services.context.get_conversation,
        read_snapshot_version=snapshot_service.get_snapshot_version,
    )


@pytest.mark.asyncio
async def test_dual_snapshot_isolation_and_cleanup_protection(tmp_path: Path) -> None:
    """旧召回固定 V1 后事件并入主题产生 V2，新旧召回各见本轮版本，且活跃引用保护历史区间不被清理。"""
    async with open_sqlite(tmp_path / "isolation.db") as db:
        await migrate_memory(db)
        await migrate_conversation(db)
        await migrate_recall(db)

        progress_service = build_recall_progress_service(db)
        snapshot_service = build_memory_snapshot_service(
            db,
            read_earliest_pinned_version=progress_service.read_earliest_pinned_snapshot_version,
        )
        conv_services = build_conversation_services(db)
        opened = await conv_services.conversations.open_conversation("char_accept")
        conv_id = opened.conversation.conversation_id
        accepted_old = await conv_services.messages.accept_message(
            conv_id, MessageCommand(content="旧问题", request_id="r1"),
        )

        # V1: 独立事件卡 card_1。
        card = _event_card("card_1", "桌宠内存优化", date(2026, 8, 10), "决定重写桌宠缓存层")
        v1 = await _seed_event(db, card, 1, _BASE_TIME)
        assert v1 == 1

        # 旧召回 A 固定到 V1（尚未完成）。
        req_old = RecallRequest(
            conversation_id=conv_id,
            turn_id=accepted_old.turn_id,
            input_version=1,
            job_id="job_old",
            retry_count=1,
        )
        prog_old = await progress_service.claim_or_resume_progress("char_accept", req_old, now=_BASE_TIME)
        await progress_service.pin_snapshot_version(
            prog_old.recall_id, execution_epoch=prog_old.execution_epoch, snapshot_version=v1, now=_BASE_TIME,
        )

        # 后台将 card_1 归并入主题 topic_1，发布 V2。
        topic = _topic_doc("topic_1", "桌宠项目", date(2026, 8, 10), "决定重写桌宠缓存层")
        v2 = await _link_event_into_topic(db, card, topic, topic_revision=1, now=_BASE_TIME + timedelta(minutes=5))
        assert v2 == 2

        # 1. 双版本隔离：V1 仍可见独立事件卡且无主题；V2 只见主题不见独立事件卡。
        v1_events = await snapshot_service.list_snapshot_event_cards(SnapshotListRequest("char_accept", v1))
        v1_topics = await snapshot_service.list_snapshot_topic_overviews(SnapshotListRequest("char_accept", v1))
        assert [item.document_id for item in v1_events.items] == ["card_1"]
        assert v1_topics.items == ()

        v2_events = await snapshot_service.list_snapshot_event_cards(SnapshotListRequest("char_accept", v2))
        v2_topics = await snapshot_service.list_snapshot_topic_overviews(SnapshotListRequest("char_accept", v2))
        assert v2_events.items == ()
        assert [item.document_id for item in v2_topics.items] == ["topic_1"]

        # 2. 超过 24 小时后尝试清理：因为旧召回仍固定 V1，历史区间必须被保护（删除 0 条）。
        later = _BASE_TIME + timedelta(hours=30)
        protected_cleanup = await snapshot_service.cleanup_snapshot_history("char_accept", now=later)
        assert protected_cleanup.deleted_rows == 0

        # 3. 释放旧召回后再次清理：失效超 24 小时的 V1 区间被成功回收。
        await progress_service.cancel_recall_progress(
            prog_old.recall_id, execution_epoch=prog_old.execution_epoch, now=later,
        )
        released_cleanup = await snapshot_service.cleanup_snapshot_history("char_accept", now=later)
        assert released_cleanup.deleted_rows >= 1


@pytest.mark.asyncio
async def test_daily_only_recall_skips_vector_search_and_context_sufficient_skips_summary(tmp_path: Path) -> None:
    """仅有 Daily 记忆时不调向量服务也能按工具读出并总结；问候语空选跳过总结。"""
    async with open_sqlite(tmp_path / "daily_only.db") as db:
        await migrate_memory(db)
        await migrate_conversation(db)
        await migrate_recall(db)

        progress_service = build_recall_progress_service(db)
        snapshot_service = build_memory_snapshot_service(db)
        conv_services = build_conversation_services(db)
        opened = await conv_services.conversations.open_conversation("char_accept")
        conv_id = opened.conversation.conversation_id

        # 仅写入一篇 2026-08-18 的 Daily，无任何 Event/Topic。
        await _seed_daily(
            db,
            date(2026, 8, 18),
            "daily_0818",
            1,
            _daily_doc(date(2026, 8, 18), "海边散步", "8月18日聊了海边看日落的心情。"),
            _BASE_TIME,
        )

        # 场景 A：用户问 8 月 18 日发生了什么，模型调用 expand(date) 后提交，向量搜索 0 次调用。
        acc_daily = await conv_services.messages.accept_message(
            conv_id, MessageCommand(content="8月18日我们聊过什么来着？", request_id="m_daily"),
        )
        search_mock = AsyncMock(return_value=())
        gateway_daily = _ScriptedGateway(
            preflight_query=None,
            selection_steps=[
                SelectionStepResponse(
                    assistant_text="",
                    tool_calls=(
                        LlmToolCall(
                            id="call_expand_daily",
                            name="expand",
                            arguments=json.dumps(
                                {"reason": "读取8月18日日记", "kind": "daily", "date": "2026-08-18"},
                                ensure_ascii=False,
                            ),
                        ),
                    ),
                ),
                SelectionStepResponse(
                    assistant_text="",
                    tool_calls=(
                        LlmToolCall(
                            id="call_finish_daily",
                            name="finish_selection",
                            arguments=json.dumps(
                                {
                                    "reason_code": "selected",
                                    "selected": [{"kind": "daily", "id": 1, "reason": "8月18日日记"}],
                                    "unresolved": ["我记不清我们约的是几点。"],
                                    "next_turn_hint": "已读8月18日海边日记",
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    ),
                ),
            ],
            summary_responses=[
                RecallSummaryResponse(content="## 日常细节\n- 8-18 聊了海边看日落。", finish_reason="stop"),
            ],
        )
        service_daily = _build_recall_service(
            progress_service=progress_service,
            snapshot_service=snapshot_service,
            conv_services=conv_services,
            gateway=gateway_daily,
            search_mock=search_mock,
        )
        res_daily = await service_daily.recall(
            RecallRequest(
                conversation_id=conv_id,
                turn_id=acc_daily.turn_id,
                input_version=1,
                job_id="job_daily",
                retry_count=1,
            )
        )
        assert res_daily.status is RecallStatus.READY
        assert "海边看日落" in (res_daily.summary or "")
        # 总结模型没有返回时间缺口，后端仍应原样交付，回复按回合重读也一致。
        assert res_daily.summary.endswith("## 我还不能确认的细节\n- 我记不清我们约的是几点。")
        assert res_daily.summary.count("我记不清我们约的是几点。") == 1
        assert await progress_service.read_recall_result(conv_id, acc_daily.turn_id, 1) == res_daily
        assert search_mock.await_count == 0

        # 场景 B：日常问候语，首轮直接 context_sufficient，跳过总结模型。
        acc_hi = await conv_services.messages.accept_message(
            conv_id, MessageCommand(content="早安呀", request_id="m_hi"),
        )
        gateway_hi = _ScriptedGateway(
            preflight_query=None,
            selection_steps=[
                SelectionStepResponse(
                    assistant_text="",
                    tool_calls=(
                        LlmToolCall(
                            id="call_skip",
                            name="finish_selection",
                            arguments=json.dumps(
                                {
                                    "reason_code": "no_memory_needed",
                                    "selected": [],
                                    "unresolved": [],
                                    "next_turn_hint": "",
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    ),
                ),
            ],
        )
        service_hi = _build_recall_service(
            progress_service=progress_service,
            snapshot_service=snapshot_service,
            conv_services=conv_services,
            gateway=gateway_hi,
            search_mock=search_mock,
        )
        res_hi = await service_hi.recall(
            RecallRequest(
                conversation_id=conv_id,
                turn_id=acc_hi.turn_id,
                input_version=acc_hi.input_version,
                job_id="job_hi",
                retry_count=1,
            )
        )
        assert res_hi.status is RecallStatus.EMPTY
        assert gateway_hi.summary_calls == 0


@pytest.mark.asyncio
async def test_summary_failure_degrades_to_incomplete_and_reply_still_succeeds(tmp_path: Path) -> None:
    """总结模型异常时召回降级为 INCOMPLETE，但回复链路仍正常冻结、生成并采用回复。"""
    async with open_sqlite(tmp_path / "degrade.db") as db:
        await migrate_memory(db)
        await migrate_conversation(db)
        await migrate_recall(db)

        progress_service = build_recall_progress_service(db)
        snapshot_service = build_memory_snapshot_service(db)
        conv_services = build_conversation_services(db)
        opened = await conv_services.conversations.open_conversation("char_accept")
        conv_id = opened.conversation.conversation_id

        await _seed_daily(
            db,
            date(2026, 8, 19),
            "daily_0819",
            1,
            _daily_doc(date(2026, 8, 19), "咖啡店", "8月19日去了一家新开的咖啡店。"),
            _BASE_TIME,
        )
        accepted = await conv_services.messages.accept_message(
            conv_id, MessageCommand(content="我上次去的咖啡店怎么样来着？", request_id="m_coffee"),
        )

        gateway = _ScriptedGateway(
            preflight_query=None,
            selection_steps=[
                SelectionStepResponse(
                    assistant_text="",
                    tool_calls=(
                        LlmToolCall(
                            id="call_expand",
                            name="expand",
                            arguments=json.dumps(
                                {"reason": "读取8月19日咖啡店日记", "kind": "daily", "date": "2026-08-19"},
                                ensure_ascii=False,
                            ),
                        ),
                    ),
                ),
                SelectionStepResponse(
                    assistant_text="",
                    tool_calls=(
                        LlmToolCall(
                            id="call_finish",
                            name="finish_selection",
                            arguments=json.dumps(
                                {
                                    "reason_code": "selected",
                                    "selected": [{"kind": "daily", "id": 1, "reason": "咖啡店日记"}],
                                    "unresolved": [],
                                    "next_turn_hint": "",
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    ),
                ),
            ],
            summary_responses=[RuntimeError("模拟总结上游故障")],
        )
        recall_service = _build_recall_service(
            progress_service=progress_service,
            snapshot_service=snapshot_service,
            conv_services=conv_services,
            gateway=gateway,
        )

        captured_recall_ids: list[str] = []

        async def run_and_capture_recall(request: RecallRequest) -> str | None:
            result = await recall_service.recall(request)
            captured_recall_ids.append(result.recall_id)
            return result.recall_id

        reply_service = ReplyService(
            ReplyInputProcessor(
                ReplyInputProcessor.build_material_loader(
                    conv_services.context.get_conversation,
                    AsyncMock(return_value=_profile()),
                    AsyncMock(return_value=_visuals()),
                ),
                ReplyInputProcessor.build_context_loader(
                    conv_services.context.get_turn_context, None,
                ),
                _SimpleCounter(),
                read_recall_result=progress_service.read_recall_result,
            ),
            StubReplyWriter(),
        )
        job_store = SQLiteReplyJobStore(db)
        executor = ReplyJobExecutor(
            job_store,
            reply_service,
            counter=_SimpleCounter(),
            run_recall=run_and_capture_recall,
        )
        claim_now = BackendTime.now()
        claimed = await job_store.claim_reply_job(
            accepted.job_id, claim_now, REPLY_LEASE.deadline(claim_now),
        )
        assert claimed is not None
        await executor.execute(claimed)

        # 召回结果记录为 INCOMPLETE，但回复仍正常采用，且冻结输入里 recall_summary 为 None。
        assert len(captured_recall_ids) == 1
        recall_result = await progress_service.read_recall_result(
            conv_id,
            accepted.turn_id,
            accepted.input_version,
        )
        assert recall_result is not None
        assert recall_result.status is RecallStatus.INCOMPLETE
        frozen_json = await job_store.get_frozen_reply_input(claimed.job_id)
        assert frozen_json is not None
        assert ReplyInput.from_frozen_json(frozen_json).recall_summary is None
        assert await conv_services.context.list_recent_adopted_turn_ids(conv_id) == (accepted.turn_id,)
