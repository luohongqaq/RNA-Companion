"""测试 09.7 正式记忆正文装填、自动附带去重日记与独立总结服务。"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from contracts.character import CharacterProfile
from contracts.conversation import ContextMessage, ConversationContext
from contracts.memory import (
    DailyMemoryContent,
    DailyMemoryDetail,
    DailyMomentView,
    DailyReflectionView,
    EventCardEntryView,
    EventCardMemoryContent,
    EventCardMemoryDetail,
    TopicCurrentStateView,
    TopicEntryView,
    TopicMemoryContent,
    TopicMemoryDetail,
    TopicSegmentView,
)
from contracts.recall import RecallStatus
from features.recall.config import RecallConfig
from features.recall.branches.memory.domain.preparation import PreflightQueryInput, RecallQueryRecord
from features.recall.branches.memory.domain.numbering import MemoryNumbering
from features.recall.branches.memory.domain.selection import MemoryFinalSelection, MemorySelectionOutcome
from features.recall.branches.user_profile.domain.numbering import UserProfileNumbering
from features.recall.branches.user_profile.domain.selection import UserProfileSelectionOutcome
from features.recall.domain.cursor import RecallCursorTable
from features.recall.domain.summary import RecallSelections
from features.recall.domain.selection import RecallReason, SelectionStepInput, SelectionStepResponse
from features.recall.branches.user_profile.domain.selection import UserProfileFinalSelection
from features.recall.domain.summary import RecallSummaryInput, RecallSummaryOutcome, RecallSummaryResponse
from features.recall.branches.memory.domain.tools import SelectedMemory, SelectionKind
from features.recall.input_processors import RecallContextInputProcessor
from features.recall.llm_writer import LlmRecallWriter
from features.recall.recall_summary_service import RecallSummaryService
from features.recall.writer import RecallWriter
from shared.llm import LlmMessage, LlmRequest, LlmResponse

_NOW = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)


def _selections(numbering, memory, profile=None):
    return RecallSelections(
        memory=MemorySelectionOutcome(
            final_selection=memory, numbering=numbering, cursor_table=RecallCursorTable(), step_count=1,
        ),
        user_profile=UserProfileSelectionOutcome(
            final_selection=profile, numbering=UserProfileNumbering(), cursor_table=RecallCursorTable(), step_count=1,
        ) if profile else None,
    )


def test_unresolved_preserves_whole_details_within_delivery_budget():
    outcome = RecallSummaryOutcome(status=RecallStatus.READY, summary="已知事实")
    detail = "我记不清时间"
    expected = f"已知事实\n\n## 我还不能确认的细节\n- {detail}"
    details = ("更长的一条缺口不能截断", detail, detail)
    assert outcome.with_unresolved(details, max_chars=len(expected)).summary == expected
    assert outcome.with_unresolved(details, max_chars=len(expected) - 1) is outcome
    assert outcome.with_unresolved((detail, detail), max_chars=2400).summary == expected
    for status in (RecallStatus.EMPTY, RecallStatus.INCOMPLETE):
        unavailable = RecallSummaryOutcome(status=status)
        assert unavailable.with_unresolved(details, max_chars=2400) is unavailable


class _SimpleCounter:
    """按字符数估算 Token 的测试计数器。"""

    def count(self, text: str) -> int:
        return len(text)

    def find_prefix_end(self, text: str, max_tokens: int) -> int:
        return min(len(text), max(0, max_tokens))


class _FakeRecallModelGateway(RecallWriter):
    """按预设序列返回总结响应或抛出异常的测试网关。"""

    def __init__(self, responses: list[RecallSummaryResponse | BaseException]) -> None:
        self._responses = list(responses)
        self.received_inputs: list[RecallSummaryInput] = []

    async def generate_preflight_query(
        self, preflight_query_input: PreflightQueryInput,
    ) -> RecallQueryRecord:
        raise AssertionError("09.7 测试不应调用首轮查询生成")

    async def request_selection_step(
        self, step_input: SelectionStepInput,
    ) -> SelectionStepResponse:
        raise AssertionError("09.7 测试不应调用选材步骤")

    async def generate_summary(
        self, summary_input: RecallSummaryInput,
    ) -> RecallSummaryResponse:
        self.received_inputs.append(summary_input)
        next_item = self._responses.pop(0)
        if isinstance(next_item, BaseException):
            raise next_item
        return next_item


def _make_profile() -> CharacterProfile:
    return CharacterProfile(
        name="安娜",
        user_appellation="阿龙",
        card="安娜是和阿龙一起打磨项目的挚友。",
        system_prompt="自然真诚地回复阿龙。",
    )


def _make_conversation_context() -> ConversationContext:
    return ConversationContext(
        history=(
            ContextMessage(
                role="user",
                content="上次聊的那个摄影展怎么样了？",
                created_at=_NOW,
            ),
            ContextMessage(
                role="character",
                content="我还记得你之前特别纠结要不要去。",
                created_at=_NOW,
            ),
        ),
        current_input=(
            ContextMessage(
                role="user",
                content="我这周末还是决定去看看。",
                created_at=_NOW,
            ),
        ),
    )


def _make_daily(doc_id: str, memory_date: date, title: str, text: str) -> DailyMemoryDetail:
    return DailyMemoryDetail(
        document_id=doc_id,
        character_id="char_01",
        memory_date=memory_date,
        title=title,
        revision=1,
        updated_at=_NOW,
        document=DailyMemoryContent(
            memory_date=memory_date,
            title=title,
            memorable_moments=(DailyMomentView(kind="emotion", text=text),),
            reflections=(DailyReflectionView(text=f"关于{title}的反思"),),
        ),
    )


def _make_event(doc_id: str, acquire_date: date, title: str, statement: str) -> EventCardMemoryDetail:
    return EventCardMemoryDetail(
        document_id=doc_id,
        character_id="char_01",
        title=title,
        acquire_date=acquire_date,
        revision=2,
        updated_at=_NOW,
        document=EventCardMemoryContent(
            name=title,
            acquire_date=acquire_date,
            entries=(
                EventCardEntryView(
                    entry_id=f"{doc_id}_e1",
                    kind="event",
                    actor="user",
                    statement=statement,
                    acquire_time=acquire_date,
                    occurrence_time=acquire_date,
                ),
            ),
        ),
    )


def _make_topic(doc_id: str, title: str, dates: list[date]) -> TopicMemoryDetail:
    entries = tuple(
        TopicEntryView(
            entry_id=f"{doc_id}_e{idx}",
            kind="event",
            actor="user",
            statement=f"{day.isoformat()} 讨论了 {title} 的进展 #{idx}",
            acquire_time=day,
            occurrence_time=day,
        )
        for idx, day in enumerate(dates, start=1)
    )
    return TopicMemoryDetail(
        document_id=doc_id,
        character_id="char_01",
        title=title,
        revision=3,
        updated_at=_NOW,
        document=TopicMemoryContent(
            topic=title,
            topic_identity=f"围绕 {title} 的长期安排",
            current_state=TopicCurrentStateView(
                text=f"{title} 仍在进行中",
                source_entry_ids=(entries[-1].entry_id,),
            ),
            segments=(
                TopicSegmentView(
                    cut_end_date=None,
                    segment_title="近期筹备",
                    topic_identity=f"围绕 {title} 的近期筹备",
                    current_state=None,
                ),
            ),
            entries=entries,
        ),
    )


def _build_service(
    *,
    dailies: dict[str, DailyMemoryDetail] | None = None,
    events: dict[str, EventCardMemoryDetail] | None = None,
    topics: dict[str, TopicMemoryDetail] | None = None,
    gateway: RecallWriter,
    config: RecallConfig | None = None,
) -> tuple[RecallSummaryService, dict[str, list[object]]]:
    daily_map = dailies or {}
    daily_by_date = {item.memory_date: item for item in daily_map.values()}
    event_map = events or {}
    topic_map = topics or {}
    calls: dict[str, list[object]] = {
        "daily": [],
        "daily_by_date": [],
        "event": [],
        "topic": [],
    }

    async def read_daily(character_id: str, snapshot_version: int, document_id: str) -> DailyMemoryDetail:
        calls["daily"].append((character_id, snapshot_version, document_id))
        return daily_map[document_id]

    async def read_daily_by_date(
        character_id: str, snapshot_version: int, memory_date: date,
    ) -> DailyMemoryDetail | None:
        calls["daily_by_date"].append((character_id, snapshot_version, memory_date))
        # 真实快照服务在当天无日记时返回 None，而不是抛出 NotFoundError。
        return daily_by_date.get(memory_date)

    async def read_event(character_id: str, snapshot_version: int, document_id: str) -> EventCardMemoryDetail:
        calls["event"].append((character_id, snapshot_version, document_id))
        return event_map[document_id]

    async def read_topic(character_id: str, snapshot_version: int, document_id: str) -> TopicMemoryDetail:
        calls["topic"].append((character_id, snapshot_version, document_id))
        return topic_map[document_id]

    service = RecallSummaryService(
        read_daily=read_daily,
        read_daily_by_date=read_daily_by_date,
        read_event_card=read_event,
        read_topic=read_topic,
        writer=gateway,
        counter=_SimpleCounter(),
        config=config or RecallConfig(),
    )
    return service, calls


def _summary_context(
    *,
    snapshot_version: int = 1,
    predecessor_summary: str | None = None,
):
    return RecallContextInputProcessor.build_context(
        recall_id=f"recall_sum_{snapshot_version}",
        execution_epoch=1,
        character_id="char_01",
        conversation_id="conv_1",
        turn_id="turn_1",
        input_version=1,
        snapshot_version=snapshot_version,
        search_deadline_at=_NOW + timedelta(seconds=15),
        character_profile=_make_profile(),
        conversation_context=_make_conversation_context(),
        predecessor_summary=predecessor_summary,
    )


@pytest.mark.asyncio
async def test_empty_selection_short_circuits_without_calling_model() -> None:
    """空选结果直接按原因返回 EMPTY 或 INCOMPLETE，不读快照也不调用总结模型。"""
    gateway = _FakeRecallModelGateway([])
    service, calls = _build_service(gateway=gateway)

    empty_outcome = await service.summarize(
        context=_summary_context(snapshot_version=5),
        selections=_selections(
            MemoryNumbering(), MemoryFinalSelection(reason=RecallReason.NO_MEMORY_NEEDED, selected=()),
        ),
    )
    assert empty_outcome.status is RecallStatus.EMPTY
    assert empty_outcome.summary == ""
    assert empty_outcome.material_bundle is None

    incomplete_outcome = await service.summarize(
        context=_summary_context(snapshot_version=5),
        selections=_selections(
            MemoryNumbering(), MemoryFinalSelection(reason=RecallReason.INCOMPLETE, selected=()),
        ),
    )
    assert incomplete_outcome.status is RecallStatus.INCOMPLETE
    assert incomplete_outcome.summary == ""
    assert gateway.received_inputs == []
    assert all(not items for items in calls.values())


@pytest.mark.asyncio
async def test_materialize_all_four_kinds_and_deduplicate_same_day_daily() -> None:
    """四类选材均按固定快照装填，同一天显式日记与两个日块/事件只送一份日记，include_daily=False 不附带。"""
    day_1 = date(2026, 8, 10)
    day_2 = date(2026, 8, 12)
    day_3 = date(2026, 8, 14)

    daily_1 = _make_daily("daily_0810", day_1, "8月10日纠结看展", "阿龙说很想去看黑白摄影展")
    daily_2 = _make_daily("daily_0812", day_2, "8月12日查票价", "阿龙查完早鸟票觉得有点贵")
    daily_3 = _make_daily("daily_0814", day_3, "8月14日加班", "阿龙加班到深夜")
    event_1 = _make_event("event_0810", day_1, "摄影展抢票", "阿龙抢到了摄影展预约资格")
    event_3 = _make_event("event_0814", day_3, "周末加班安排", "阿龙周六上午要临时加班")
    topic_1 = _make_topic("topic_exhibition", "摄影展计划", [day_1, day_2])

    numbering = MemoryNumbering()
    id_daily_1, numbering = numbering.assign(
        kind=SelectionKind.DAILY, document_id="daily_0810", revision=1, title=daily_1.title, acquire_date=day_1,
    )
    id_event_1, numbering = numbering.assign(
        kind=SelectionKind.EVENT, document_id="event_0810", revision=2, title=event_1.title, acquire_date=day_1,
    )
    id_topic_day_2, numbering = numbering.assign(
        kind=SelectionKind.TOPIC_DAY, document_id="topic_exhibition", revision=3, title=topic_1.title,
        acquire_date=day_2, segment_index=1,
    )
    id_topic_overview, numbering = numbering.assign(
        kind=SelectionKind.TOPIC_OVERVIEW, document_id="topic_exhibition", revision=3, title=topic_1.title,
        range_start_date=day_1, range_end_date=day_2,
    )
    id_event_3, numbering = numbering.assign(
        kind=SelectionKind.EVENT, document_id="event_0814", revision=2, title=event_3.title, acquire_date=day_3,
    )

    gateway = _FakeRecallModelGateway([
        RecallSummaryResponse(content="## 事件发展\n- 8-10 预约了摄影展，8-12 还在权衡票价。", finish_reason="stop"),
    ])
    service, calls = _build_service(
        dailies={"daily_0810": daily_1, "daily_0812": daily_2, "daily_0814": daily_3},
        events={"event_0810": event_1, "event_0814": event_3},
        topics={"topic_exhibition": topic_1},
        gateway=gateway,
    )

    selections = _selections(
        numbering,
        MemoryFinalSelection(
            reason=RecallReason.SELECTED,
            selected=(
                SelectedMemory(kind=SelectionKind.DAILY, id=id_daily_1, reason="记录了最初想看展的原因"),
                SelectedMemory(kind=SelectionKind.EVENT, id=id_event_1, reason="确认已经抢到预约", include_daily=True),
                SelectedMemory(kind=SelectionKind.TOPIC_DAY, id=id_topic_day_2, reason="记录了票价顾虑"),
                SelectedMemory(kind=SelectionKind.TOPIC_OVERVIEW, id=id_topic_overview, reason="补齐整件事最新状态"),
                SelectedMemory(
                    kind=SelectionKind.EVENT, id=id_event_3, reason="只看加班事实即可", include_daily=False,
                ),
            ),
            unresolved=("还不确定周六上午加班几点结束",),
            selection_summary="上次已预约。",
        ),
        UserProfileFinalSelection(
            reason=RecallReason.INCOMPLETE, selected=(), unresolved=("画像内部错误",),
            selection_summary="无正文的判断不应交付。",
        ),
    )
    outcome = await service.summarize(
        context=_summary_context(
            snapshot_version=7,
            predecessor_summary="上一窗口聊过阿龙最近喜欢上胶片摄影。",
        ),
        selections=selections,
    )

    assert outcome.status is RecallStatus.READY
    assert "8-10 预约了摄影展" in outcome.summary
    assert outcome.material_bundle is not None
    # 8-10 显式已选，不重复附带；8-12 由 TOPIC_DAY 自动附带；8-14 因 include_daily=False 不附带。
    assert outcome.material_bundle.attached_daily_dates == (day_2,)
    assert outcome.material_bundle.skipped_daily_dates == ()
    daily_docs = [item.document_id for item in outcome.material_bundle.items if item.kind is SelectionKind.DAILY]
    assert daily_docs == ["daily_0810", "daily_0812"]
    # 同主题选中日块和概览，只读取一次快照缓存复用。
    assert len(calls["topic"]) == 1
    assert calls["daily_by_date"] == [("char_01", 7, day_2)]

    # 核对送入总结模型的提示词替换和载荷字段。
    sent_messages = gateway.received_inputs[0].messages
    assert "阿龙" in sent_messages[0].content
    assert "不能据此断言从未记录" in sent_messages[0].content
    assert "{{ user_name }}" not in sent_messages[0].content
    payload = json.loads(sent_messages[1].content)
    assert payload["CHAT_CONTEXT"][0] == {"role": "summary", "content": "上一窗口聊过阿龙最近喜欢上胶片摄影。"}
    assert "SELECTION_UNRESOLVED" not in payload
    assert payload["MEMORY_SELECTION_SUMMARY"] == "上次已预约。"
    assert "USER_PROFILE_SELECTION_SUMMARY" not in payload
    assert "还不确定周六上午加班几点结束" not in sent_messages[1].content
    assert outcome.summary.endswith("## 我还不能确认的细节\n- 还不确定周六上午加班几点结束")
    assert "画像内部错误" not in outcome.summary
    assert "8月10日纠结看展" in payload["MEMORIES"]
    assert "8月12日查票价" in payload["MEMORIES"]
    assert "8月14日加班" not in payload["MEMORIES"]
    assert "覆盖进展日期：2026-08-10 至 2026-08-12" in payload["MEMORIES"]


@pytest.mark.asyncio
async def test_auto_daily_respects_missing_cap_and_token_budget() -> None:
    """自动附带日记缺失、超过篇数上限或超出总 Token 预算时平滑跳过。"""
    day_1 = date(2026, 8, 1)
    day_2 = date(2026, 8, 2)
    day_3 = date(2026, 8, 3)
    day_4 = date(2026, 8, 4)

    # day_1 缺日记；day_2 超长放不下预算；day_3 正常附带；day_4 超过 max_attached_dailies=1 上限。
    daily_2 = _make_daily("daily_2", day_2, "超长日记", "很长的内容" * 80)
    daily_3 = _make_daily("daily_3", day_3, "简短日记", "短内容")
    daily_4 = _make_daily("daily_4", day_4, "第四天", "另一条")
    events = {
        f"e{idx}": _make_event(f"e{idx}", day, f"事件{idx}", "简短进展")
        for idx, day in enumerate((day_1, day_2, day_3, day_4), start=1)
    }

    numbering = MemoryNumbering()
    selected = []
    for idx, day in enumerate((day_1, day_2, day_3, day_4), start=1):
        item_id, numbering = numbering.assign(
            kind=SelectionKind.EVENT, document_id=f"e{idx}", revision=2, title=f"事件{idx}", acquire_date=day,
        )
        selected.append(SelectedMemory(kind=SelectionKind.EVENT, id=item_id, reason=f"线索{idx}"))

    gateway = _FakeRecallModelGateway([
        RecallSummaryResponse(content="## 事件发展\n- 保留了 8-3 的简短背景。", finish_reason="stop"),
    ])
    service, _ = _build_service(
        dailies={"daily_2": daily_2, "daily_3": daily_3, "daily_4": daily_4},
        events=events,
        gateway=gateway,
        config=RecallConfig(summary_material_token_budget=300, max_attached_dailies=1),
    )

    outcome = await service.summarize(
        context=_summary_context(snapshot_version=2),
        selections=_selections(numbering, MemoryFinalSelection(reason=RecallReason.SELECTED, selected=tuple(selected))),
    )

    assert outcome.status is RecallStatus.READY
    assert outcome.material_bundle is not None
    assert outcome.material_bundle.attached_daily_dates == (day_3,)
    assert outcome.material_bundle.skipped_daily_dates == (day_1, day_2, day_4)


@pytest.mark.asyncio
async def test_summary_retries_once_on_invalid_output_and_succeeds() -> None:
    """首次输出超字数时反馈纠错 1 次，第二次合规后返回 READY。"""
    day_1 = date(2026, 8, 10)
    daily_1 = _make_daily("daily_1", day_1, "日记", "阿龙说想学吉他")
    numbering = MemoryNumbering()
    item_id, numbering = numbering.assign(
        kind=SelectionKind.DAILY, document_id="daily_1", revision=1, title="日记", acquire_date=day_1,
    )

    gateway = _FakeRecallModelGateway([
        RecallSummaryResponse(content="太长了" * 50, finish_reason="stop"),
        RecallSummaryResponse(content="## 事件发展\n- 8-10 提到想学吉他。", finish_reason="stop"),
    ])
    service, _ = _build_service(
        dailies={"daily_1": daily_1},
        gateway=gateway,
        config=RecallConfig(summary_max_chars=60, max_summary_retries=1),
    )

    outcome = await service.summarize(
        context=_summary_context(snapshot_version=1),
        selections=_selections(numbering, MemoryFinalSelection(
            reason=RecallReason.SELECTED,
            selected=(SelectedMemory(kind=SelectionKind.DAILY, id=item_id, reason="相关日记"),),
        )),
    )

    assert outcome.status is RecallStatus.READY
    assert outcome.retry_count == 1
    assert len(gateway.received_inputs) == 2
    assert "超过 60 字上限" in gateway.received_inputs[1].messages[-1].content


@pytest.mark.asyncio
async def test_summary_null_returns_empty_and_persistent_failure_falls_back_to_incomplete() -> None:
    """模型输出 null 返回 EMPTY；重试后仍不合规或抛异常时降级返回 INCOMPLETE。"""
    day_1 = date(2026, 8, 10)
    daily_1 = _make_daily("daily_1", day_1, "日记", "无关闲聊")
    numbering = MemoryNumbering()
    item_id, numbering = numbering.assign(
        kind=SelectionKind.DAILY, document_id="daily_1", revision=1, title="日记", acquire_date=day_1,
    )
    selection = MemoryFinalSelection(
        reason=RecallReason.SELECTED,
        selected=(SelectedMemory(kind=SelectionKind.DAILY, id=item_id, reason="核验一下"),),
    )

    # 1. 模型输出 null -> EMPTY
    null_gateway = _FakeRecallModelGateway([RecallSummaryResponse(content="null", finish_reason="stop")])
    null_service, _ = _build_service(dailies={"daily_1": daily_1}, gateway=null_gateway)
    null_outcome = await null_service.summarize(
        context=_summary_context(snapshot_version=1),
        selections=_selections(numbering, selection),
    )
    assert null_outcome.status is RecallStatus.EMPTY
    assert null_outcome.summary == ""

    # 2. 两次输出 finish_reason != "stop" -> 降级 INCOMPLETE
    truncated_gateway = _FakeRecallModelGateway([
        RecallSummaryResponse(content="半截总结", finish_reason="length"),
        RecallSummaryResponse(content="还是半截", finish_reason="length"),
    ])
    truncated_service, _ = _build_service(dailies={"daily_1": daily_1}, gateway=truncated_gateway)
    truncated_outcome = await truncated_service.summarize(
        context=_summary_context(snapshot_version=1),
        selections=_selections(numbering, selection),
    )
    assert truncated_outcome.status is RecallStatus.INCOMPLETE
    assert truncated_outcome.summary == ""
    assert truncated_outcome.retry_count == 1
    assert truncated_outcome.error_message is not None

    # 3. 模型异常 -> 降级 INCOMPLETE；CancelledError 必须透传
    error_gateway = _FakeRecallModelGateway([RuntimeError("network down")])
    error_service, _ = _build_service(dailies={"daily_1": daily_1}, gateway=error_gateway)
    error_outcome = await error_service.summarize(
        context=_summary_context(snapshot_version=1),
        selections=_selections(numbering, selection),
    )
    assert error_outcome.status is RecallStatus.INCOMPLETE
    assert error_outcome.summary == ""

    cancel_gateway = _FakeRecallModelGateway([asyncio.CancelledError()])
    cancel_service, _ = _build_service(dailies={"daily_1": daily_1}, gateway=cancel_gateway)
    with pytest.raises(asyncio.CancelledError):
        await cancel_service.summarize(
            context=_summary_context(snapshot_version=1),
            selections=_selections(numbering, selection),
        )


@pytest.mark.asyncio
async def test_llm_failure_log_keeps_stage_but_omits_private_payload(caplog):
    """失败诊断保留耗时与模型名，不复制请求或异常原文。"""
    class SlowClient:
        async def generate(self, request):
            raise TimeoutError("private-response")

    writer = LlmRecallWriter(SlowClient(), model="test-model")
    with pytest.raises(TimeoutError):
        await writer.generate_summary(RecallSummaryInput(
            messages=(LlmMessage("user", "private-request"),), timeout_seconds=0.1,
        ))
    assert "recall.llm_failed stage=summary model=test-model" in caplog.text
    assert "duration_ms=" in caplog.text
    assert "error_type=TimeoutError" in caplog.text
    assert "private-" not in caplog.text


@pytest.mark.asyncio
async def test_llm_writer_preserves_unspecified_summary_timeout_and_low_reasoning() -> None:
    """直接调用写入器时保留未指定的超时，线上超时由总结服务传入。"""
    captured_requests: list[LlmRequest] = []

    class _StubLlmClient:
        async def generate(self, request: LlmRequest) -> LlmResponse:
            captured_requests.append(request)
            return LlmResponse(content="## 事件发展\n- 已整理完成。", model=request.model, finish_reason="stop")

    gateway = LlmRecallWriter(
        _StubLlmClient(),  # type: ignore[arg-type]
        model="deepseek-chat",
        summary_max_output_tokens=1536,
    )
    response = await gateway.generate_summary(
        RecallSummaryInput(
            messages=(
                LlmMessage("system", "总结规则"),
                LlmMessage("user", "{}"),
            ),
        )
    )

    assert response.content == "## 事件发展\n- 已整理完成。"
    assert response.finish_reason == "stop"
    assert len(captured_requests) == 1
    assert captured_requests[0].timeout_seconds is None
    assert captured_requests[0].reasoning_effort == "low"
    assert captured_requests[0].json_mode is False
    assert captured_requests[0].max_output_tokens == 1536


@pytest.mark.asyncio
async def test_summary_single_item_token_limit_prevents_monopolizing_budget() -> None:
    """单份总结材料超出 summary_item_token_limit 时应截断单份，避免挤掉后续选材。"""
    day_1 = date(2026, 8, 1)
    day_2 = date(2026, 8, 2)
    huge_event = _make_event("e_huge", day_1, "超长事件", "很长很长的细节" * 40)
    normal_event = _make_event("e_normal", day_2, "关键后续", "第二天顺利解决了问题")

    numbering = MemoryNumbering()
    id1, numbering = numbering.assign(
        kind=SelectionKind.EVENT, document_id="e_huge", revision=2, title="超长事件", acquire_date=day_1,
    )
    id2, numbering = numbering.assign(
        kind=SelectionKind.EVENT, document_id="e_normal", revision=2, title="关键后续", acquire_date=day_2,
    )

    gateway = _FakeRecallModelGateway([
        RecallSummaryResponse(content="## 事件发展\n- 两天记录均已纳入总结。", finish_reason="stop"),
    ])
    service, _ = _build_service(
        events={"e_huge": huge_event, "e_normal": normal_event},
        gateway=gateway,
        config=RecallConfig(
            summary_material_token_budget=260,
            summary_item_token_limit=120,
            max_attached_dailies=0,
        ),
    )

    outcome = await service.summarize(
        context=_summary_context(snapshot_version=2),
        selections=_selections(numbering, MemoryFinalSelection(
            reason=RecallReason.SELECTED,
            selected=(
                SelectedMemory(kind=SelectionKind.EVENT, id=id1, reason="超长首条", include_daily=False),
                SelectedMemory(kind=SelectionKind.EVENT, id=id2, reason="关键次条", include_daily=False),
            ),
        )),
    )

    assert outcome.status is RecallStatus.READY
    assert outcome.material_bundle is not None
    assert [item.document_id for item in outcome.material_bundle.items] == ["e_huge", "e_normal"]
    assert outcome.material_bundle.items[0].token_count <= 120
    # 总结阶段使用配置的单次上限。
    assert gateway.received_inputs[0].timeout_seconds == 10.0
