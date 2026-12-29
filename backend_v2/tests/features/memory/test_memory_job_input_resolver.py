"""验证日记和事件按本次可用摘要取材，并拒绝残缺的前驱原文。"""

from dataclasses import replace
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock

import pytest

from contracts.context_compaction import PredecessorContext, SnapshotNotFound
from contracts.conversation import InheritedSource, SourceMessage, TurnSource, WindowSource
from contracts.memory import MemorySourceChanged
from features.memory.domain.memory_source import TurnRange
from features.memory.production.input_processor import MemoryInputProcessor


def make_turn(seq: int, *, window_id: str = "w0") -> TurnSource:
    """构造前驱窗口的一个完整轮。"""
    created = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    user = SourceMessage(
        message_id=f"u{seq}", turn_id=f"t{seq}", message_seq=1, role="user",
        content=f"第 {seq} 轮", visual=None, created_at=created,
        local_date=date(2026, 1, 1),
    )
    reply = SourceMessage(
        message_id=f"a{seq}", turn_id=f"t{seq}", message_seq=2, role="character",
        content=f"回复 {seq}", visual=None, created_at=created,
        local_date=date(2026, 1, 1),
    )
    return TurnSource(
        turn_id=f"t{seq}", window_id=window_id, turn_seq=seq, input_version=1,
        user_messages=(user,), accepted_reply=reply,
    )


def make_inherited(count: int, *, predecessor: str = "w0") -> InheritedSource:
    """构造对话给出的前驱材料。"""
    return InheritedSource(
        predecessor_window_id=predecessor,
        through_seq=count,
        complete_turns=tuple(make_turn(seq) for seq in range(1, count + 1)),
    )


def make_summary(
    *, snapshot_id: str = "s1", content_hash: str = "h1", window_id: str = "w0",
) -> PredecessorContext:
    """构造一份已发布摘要的公开读模型。"""
    return PredecessorContext(
        window_id=window_id, snapshot_id=snapshot_id,
        from_turn_seq=1, through_turn_seq=6,
        summary_text="摘要正文", content_hash=content_hash,
        summary_json=None, source_turn_ids=("t1", "t2"),
    )


def source(inherited):
    return WindowSource("conv", (make_turn(13, window_id="w1"),), inherited)


@pytest.mark.parametrize("day", [None, date(2026, 1, 1)])
async def test_retry_reads_newly_published_summary(day):
    reader = AsyncMock(side_effect=[None, make_summary()])
    store = AsyncMock()
    processor = MemoryInputProcessor(store, reader, AsyncMock(), AsyncMock())
    window = source(make_inherited(12))
    first = await processor.assemble_window_context("w1", window, memory_date=day)
    retry = await processor.assemble_window_context("w1", window, memory_date=day)
    assert first.predecessor_summary is None
    assert first.predecessor_source.complete_turns == window.inherited.complete_turns[-8:]
    assert retry.predecessor_summary.text == "摘要正文"
    assert retry.predecessor_summary.coverage == TurnRange(1, 6)
    assert retry.predecessor_summary.source_turn_ids == ("t1", "t2")
    assert retry.predecessor_source.complete_turns == window.inherited.complete_turns[-4:]
    assert [call.args for call in reader.await_args_list] == [("w0", None), ("w0", None)]
    assert not store.mock_calls


async def test_merge_pending_windows_keeps_only_first_predecessor():
    """补写两窗时，保留各轮真实来源，只读取首窗前驱的摘要。"""
    first = source(make_inherited(12))
    second = WindowSource("conv", (make_turn(14, window_id="w2"),), InheritedSource(
        predecessor_window_id="w1", through_seq=13, complete_turns=first.turns,
    ))
    read_summary = AsyncMock(return_value=make_summary())
    processor = MemoryInputProcessor(AsyncMock(), read_summary, AsyncMock(side_effect=[first, second]), AsyncMock())

    conversation_id, context = await processor._merge_pending_window_contexts(
        "character", ("w1", "w2"), date(2026, 1, 1),
    )

    assert conversation_id == "conv"
    assert context.current_turns == first.turns + second.turns
    assert context.predecessor_source.complete_turns == first.inherited.complete_turns[-4:]
    assert context.predecessor_summary.snapshot_id == "s1"
    read_summary.assert_awaited_once_with("w0", None)


async def test_no_predecessor_skips_summary_query():
    reader = AsyncMock()
    processor = MemoryInputProcessor(AsyncMock(), reader, AsyncMock(), AsyncMock())
    result = await processor.assemble_window_context("w1", source(None))
    assert result.predecessor_summary is result.predecessor_source is None
    reader.assert_not_awaited()


@pytest.mark.parametrize("count", [0, 1, 3, 4, 5, 8, 9])
@pytest.mark.parametrize("summary", [None, make_summary()])
async def test_tail_length_depends_only_on_available_summary(count, summary):
    processor = MemoryInputProcessor(AsyncMock(), AsyncMock(return_value=summary), AsyncMock(), AsyncMock())
    inherited = make_inherited(count)
    result = await processor.assemble_window_context("w1", source(inherited))
    tail = result.predecessor_source.complete_turns if result.predecessor_source else ()
    assert tail == inherited.complete_turns[-(4 if summary else 8):]


@pytest.mark.parametrize("inherited", [
    make_inherited(1, predecessor="w1"),
    replace(make_inherited(2), complete_turns=(make_turn(1), make_turn(2, window_id="other"))),
    replace(make_inherited(3), complete_turns=(make_turn(1), make_turn(3))),
    replace(make_inherited(2), complete_turns=(make_turn(2), make_turn(2))),
    replace(make_inherited(2), complete_turns=(make_turn(1),)),
    replace(make_inherited(2), complete_turns=()),
])
async def test_invalid_predecessor_material_is_rejected(inherited):
    processor = MemoryInputProcessor(AsyncMock(), AsyncMock(return_value=None), AsyncMock(), AsyncMock())
    with pytest.raises(MemorySourceChanged):
        await processor.assemble_window_context("w1", source(inherited))


@pytest.mark.parametrize("invalid", [
    make_summary(window_id="other"), replace(make_summary(), through_turn_seq=0),
    SnapshotNotFound("missing"),
])
async def test_invalid_summary_does_not_fall_back_to_raw_turns(invalid):
    processor = MemoryInputProcessor(AsyncMock(), AsyncMock(side_effect=[invalid]), AsyncMock(), AsyncMock())
    with pytest.raises(MemorySourceChanged):
        await processor.assemble_window_context("w1", source(make_inherited(10)))
